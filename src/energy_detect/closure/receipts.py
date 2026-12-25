"""从 ITSM 读回巡检结论：回执同步与状态推进（Task 39）。

本产品不自动判定结案。巡检班在 ITSM 内完成核查后，本产品读回执把状态
推进到「已核查 / 已结案」，并把巡检结论写回经验库（id 38）。这是一条
读方向的入站调用（GET 回执），同样有真实协议与凭据位：

- ``GET {itsm_base_url}/api/v1/work-orders/{work_order_no}``
  （``Authorization: Bearer $ITSM_TOKEN``）读回执状态与核查结论；
- 回执状态映射到本产品状态机：``completed`` → 已核查，``closed`` → 已结案；
  状态推进必须经状态机校验（id 12，actor=``itsm:单号``），非法推进拒绝
  并留审计；
- 回执里带巡检结论文本 → 写回 ``past_conclusion`` 台账（交由 id 38 落库）；
- 读回失败（404 工单不存在 / 5xx / 超时）时显式报错并留在原状态，
  **不猜测推进**。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from ..config import load_app_config
from ..ledger import Ledger
from .experience import record_conclusion
from .state import StateMachine, VerdictState

#: 回执状态 → 本产品状态机映射（仅 completed/closed 推进；其余不推进）
RECEIPT_STATE_MAP: dict[str, VerdictState] = {
    "completed": VerdictState.INSPECTED,
    "closed": VerdictState.CLOSED,
}

WORK_ORDER_PATH = "/api/v1/work-orders"


class ItsmReceiptError(RuntimeError):
    """回执读回错误基类。"""

    error_code = "ITSM_RECEIPT_ERROR"


class ReceiptNotFound(ItsmReceiptError):
    """404 工单不存在：显式报错并留在原状态。"""

    error_code = "ITSM_RECEIPT_NOT_FOUND"


@dataclass(frozen=True)
class ReceiptSyncResult:
    """一次回执同步的结果。"""

    work_order_no: str
    from_state: VerdictState
    to_state: VerdictState | None  # None = 未推进（终态/未映射状态/读回失败保持原状）
    conclusion_recorded: bool = False  # 是否写回经验库（id 38）
    note: str = ""


class ReceiptSync:
    """ITSM 回执读回与状态推进。"""

    def __init__(
        self,
        ledger: Ledger,
        *,
        base_url: str | None = None,
        token: str | None = None,
        http_client: Any | None = None,
        state_machine: StateMachine | None = None,
        max_retries: int = 3,
        retry_base_s: float = 0.5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._ledger = ledger
        cfg = load_app_config()
        self._base_url = (
            base_url
            or os.environ.get("ITSM_BASE_URL", "").strip()
            or cfg.integration.itsm_base_url
        ).rstrip("/")
        self._token = token if token is not None else os.environ.get("ITSM_TOKEN", "").strip()
        self._http = http_client if http_client is not None else httpx.Client(timeout=30.0)
        self._sm = state_machine or StateMachine(ledger=ledger)
        self._max_retries = max_retries
        self._retry_base_s = retry_base_s
        self._sleep = sleep

    def sync(
        self,
        work_order_no: str,
        meter_id: str,
        period: str,
        anomaly_type: str = "",
        window_start: str = "",
    ) -> ReceiptSyncResult:
        """读回一张工单的回执并推进状态/回写经验库。

        读回失败（404/5xx/超时）显式报错并留在原状态——**不猜测推进**：
        异常路径不写状态、不写经验库。
        """
        self._require_endpoint()
        current_state = self._current_state(meter_id, period)
        data = self._get_receipt(work_order_no)

        # 1. 状态映射与推进（必须经状态机校验，actor=itsm:单号）
        to_state: VerdictState | None = None
        note = ""
        raw_status = str(data.get("status", "")).strip().lower()
        target = RECEIPT_STATE_MAP.get(raw_status)
        if target is None:
            note = f"回执状态 {raw_status!r} 不映射推进（仅 completed/closed 推进）"
        else:
            to_state = self._sm.transition(
                current_state, target, f"itsm:{work_order_no}", meter_id, period
            )
            self._ledger.set_verdict_state(meter_id, period, to_state.value)

        # 2. 巡检结论文本 → 写回经验库（交由 id 38 落库）
        conclusion_recorded = False
        conclusion_text = str(data.get("conclusion", "") or "").strip()
        if conclusion_text and to_state is not None:
            record_conclusion(
                self._ledger,
                meter_id=meter_id,
                anomaly_type=anomaly_type or "unknown",
                window_start=window_start or period,
                conclusion=conclusion_text,
                checked_by=str(data.get("checked_by", "") or "ITSM 回执"),
                work_order_no=work_order_no,
            )
            conclusion_recorded = True
        elif conclusion_text and to_state is None:
            note = (note + "；" if note else "") + "回执带结论但状态未推进，结论暂不入库"

        return ReceiptSyncResult(
            work_order_no=work_order_no,
            from_state=current_state,
            to_state=to_state,
            conclusion_recorded=conclusion_recorded,
            note=note,
        )

    # ------------------------------------------------------------------ 内部

    def _require_endpoint(self) -> None:
        if not self._base_url:
            raise ItsmReceiptError(
                "缺少 ITSM 基地址：请配置 config.toml [integration].itsm_base_url "
                "或环境变量 ITSM_BASE_URL"
            )
        if not self._token:
            raise ItsmReceiptError(
                "缺少 ITSM_TOKEN 环境变量：凭据一律从环境变量读取（模板见 .env.example）"
            )

    def _current_state(self, meter_id: str, period: str) -> VerdictState:
        state = self._ledger.query_verdict_state(meter_id, period)
        if state is None:
            raise ItsmReceiptError(f"({meter_id}, {period}) 无判定记录，无法同步回执")
        return VerdictState(state)

    def _get_receipt(self, work_order_no: str) -> dict[str, Any]:
        """GET 回执（带指数退避重试）；404/耗尽显式报错。"""
        url = f"{self._base_url}{WORK_ORDER_PATH}/{work_order_no}"
        headers = {"Authorization": f"Bearer {self._token}"}
        last_error = ""
        for attempt in range(self._max_retries + 1):
            try:
                resp = self._http.get(url, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"TIMEOUT:{type(exc).__name__}"
                if attempt < self._max_retries:
                    self._sleep(self._retry_base_s * (2 ** attempt))
                    continue
                break
            status = resp.status_code
            if status == 200:
                try:
                    data = resp.json()
                except Exception:  # noqa: BLE001
                    data = None
                if not isinstance(data, dict):
                    raise ItsmReceiptError(
                        f"ITSM 回执响应非 JSON 对象：{resp.text[:200]}"
                    )
                return data
            if status == 404:
                raise ReceiptNotFound(
                    f"工单 {work_order_no} 在 ITSM 中不存在（HTTP 404），"
                    f"留在原状态不猜测推进"
                )
            if 500 <= status < 600:
                last_error = f"HTTP_{status}"
                if attempt < self._max_retries:
                    self._sleep(self._retry_base_s * (2 ** attempt))
                    continue
                break
            raise ItsmReceiptError(
                f"ITSM 回执读回返回 {status}：{resp.text[:200]}（请核对凭据与端点）"
            )
        raise ItsmReceiptError(
            f"ITSM 回执读回失败（{last_error}），重试 {self._max_retries} 次耗尽，"
            f"留在原状态不猜测推进"
        )


__all__ = [
    "RECEIPT_STATE_MAP",
    "ItsmReceiptError",
    "ReceiptNotFound",
    "ReceiptSync",
    "ReceiptSyncResult",
]