"""ITSM 幂等写回客户端（Task 37）。

本轮最硬的一条真实外发路径：出站写回院内 ITSM 工单系统。

- ``POST {itsm_base_url}/api/v1/work-orders``，
  ``Authorization: Bearer $ITSM_TOKEN``（环境变量），
  ``Idempotency-Key: sha256(meter_id|period|anomaly_type)``（64 位小写十六进制）；
- body 字段与 ``docs/integration-spec.md`` §4 / ``spec.md``「输出闭环」逐字对齐
  （:meth:`energy_detect.models.Ticket.to_body`）；
- 幂等：同键重投返回同一 ``work_order_no`` 且不产生第二张单
  （本地回执命中直接返回；服务端 409 幂等命中按同一回执号处理）；
- 错误处理：422 字段不合规 → 显式报错并指出不合格字段（不重试）；
  5xx 与超时 → 指数退避重投，重试耗尽后进本地**待发队列**
  （人工可见、可手动重发，:meth:`ItsMClient.resend_pending`）；
- 回执 ``work_order_no``、幂等键与本次请求全文一并落本地台账（receipt 表，
  幂等键唯一），可按 ``(meter_id, period)`` 反查完整派单记录；
- **责任边界**：写回只发生在「已派单」这一步，且必须人工确认闸门
  （id 36，:class:`~energy_detect.closure.confirm.ConfirmationGate`）先过；
  注入 gate 时客户端内置拦截，未确认零外发。

真实端点尚未实连（院内 ITSM 为内网部署，本轮无真实凭据），验收用
``pytest_httpserver`` 本地协议替身（仅测试层，见 docs/integration-spec.md §0）。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import httpx

from ..config import load_app_config
from ..ledger import Ledger
from ..models import CN_TZ, Receipt, Ticket
from .confirm import ConfirmationGate

#: ITSM 写回端点路径（与 integration-spec.md §4 一致）
WORK_ORDER_PATH = "/api/v1/work-orders"


def idempotency_key(meter_id: str, period: str, anomaly_type: str) -> str:
    """幂等键 = sha256(meter_id|period|anomaly_type)，64 位小写十六进制。"""
    raw = f"{meter_id}|{period}|{anomaly_type}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ItsmError(RuntimeError):
    """ITSM 客户端错误基类。"""

    error_code = "ITSM_ERROR"


class ItsmFieldInvalid(ItsmError):
    """422 字段不合规：显式报错并指出不合格字段，不重试。"""

    error_code = "ITSM_FIELD_INVALID"


class ItsmRetryExhausted(ItsmError):
    """5xx/超时重试耗尽：进本地待发队列（人工可见、可手动重发）。"""

    error_code = "ITSM_SERVER_ERROR"


@dataclass(frozen=True)
class DispatchResult:
    """一次派单的结果。"""

    receipt: Receipt
    idempotent_replay: bool  # True = 本地幂等命中或服务端 409 命中
    pending_send_id: int | None = None


class ItsMClient:
    """ITSM 工单幂等写回客户端。"""

    def __init__(
        self,
        ledger: Ledger,
        *,
        base_url: str | None = None,
        token: str | None = None,
        http_client: Any | None = None,
        gate: ConfirmationGate | None = None,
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
        self._gate = gate
        self._max_retries = max_retries
        self._retry_base_s = retry_base_s
        self._sleep = sleep

    # ------------------------------------------------------------------ 派单

    def dispatch(self, ticket: Ticket) -> DispatchResult:
        """派单：人工确认闸门内置拦截 → 本地幂等 → 真实外发（退避重投）。"""
        self._require_endpoint()
        # 1. 确认闸门内置拦截（客户端层，不依赖调用方自觉）：未确认零外发
        if self._gate is not None:
            self._gate.guard_dispatch(ticket.meter_id, ticket.period)
        # 2. 本地幂等：同键已有回执 → 返回同一回执号，不再外发、不产生第二张单
        key = idempotency_key(ticket.meter_id, ticket.period, ticket.anomaly_type)
        existing = self._ledger.query_receipt_by_key(key)
        if existing is not None:
            return DispatchResult(receipt=existing, idempotent_replay=True)
        # 3. 真实外发
        body_json = json.dumps(ticket.to_body(), ensure_ascii=False)
        receipt, replay = self._send_with_retry(
            key=key,
            body_json=body_json,
            meter_id=ticket.meter_id,
            period=ticket.period,
            anomaly_type=ticket.anomaly_type,
        )
        return DispatchResult(receipt=receipt, idempotent_replay=replay)

    def resend_pending(self, pending_id: int) -> DispatchResult:
        """手动重发待发队列条目（重试耗尽的派单不静默丢弃）。"""
        rows = self._ledger.list_pending()
        row = next((r for r in rows if r["id"] == pending_id), None)
        if row is None:
            raise ItsmError(f"待发队列 #{pending_id} 不存在或已清空")
        self._require_endpoint()
        receipt, replay = self._send_with_retry(
            key=row["idempotency_key"],
            body_json=row["ticket_body"],
            meter_id=row["meter_id"],
            period=row["period"],
            anomaly_type=row["anomaly_type"],
        )
        # 重发成功 → 移出待发队列
        self._ledger.clear_pending(row["idempotency_key"])
        return DispatchResult(receipt=receipt, idempotent_replay=replay,
                              pending_send_id=pending_id)

    def list_pending(self) -> list[dict[str, Any]]:
        """待发队列（面板可见）。"""
        return self._ledger.list_pending()

    # ------------------------------------------------------------------ 内部

    def _require_endpoint(self) -> None:
        if not self._base_url:
            raise ItsmError(
                "缺少 ITSM 基地址：请配置 config.toml [integration].itsm_base_url "
                "或环境变量 ITSM_BASE_URL"
            )
        if not self._token:
            raise ItsmError(
                "缺少 ITSM_TOKEN 环境变量：凭据一律从环境变量读取（模板见 .env.example）"
            )

    def _send_with_retry(
        self, *, key: str, body_json: str, meter_id: str, period: str, anomaly_type: str
    ) -> tuple[Receipt, bool]:
        """带指数退避的外发；返回 (回执, 是否幂等命中)。

        - 200/201 → 落回执并返回；
        - 409 → 服务端幂等命中，按同一回执号处理（不产生第二张单）；
        - 422 → :class:`ItsmFieldInvalid`（指出不合格字段，不重试）；
        - 5xx/超时 → 指数退避重试 max_retries 次，耗尽进待发队列并抛
          :class:`ItsmRetryExhausted`；
        - 其他 4xx → 显式报错不重试。
        """
        url = self._base_url + WORK_ORDER_PATH
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Idempotency-Key": key,
            "Content-Type": "application/json",
        }
        last_error = ""
        for attempt in range(self._max_retries + 1):
            try:
                resp = self._http.post(url, content=body_json.encode("utf-8"), headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"TIMEOUT:{type(exc).__name__}"
                if attempt < self._max_retries:
                    self._sleep(self._retry_base_s * (2 ** attempt))
                    continue
                break
            status = resp.status_code
            if status in (200, 201):
                return self._save_receipt(key, body_json, meter_id, period, anomaly_type,
                                          resp, replay=False), False
            if status == 409:
                # 幂等命中：服务端返回原回执号，按同一回执处理
                data = self._safe_json(resp)
                work_order_no = str(data.get("work_order_no", "")).strip()
                if not work_order_no:
                    raise ItsmError(
                        f"ITSM 返回 409 幂等命中但响应无 work_order_no：{resp.text[:200]}"
                    )
                return self._save_receipt(key, body_json, meter_id, period, anomaly_type,
                                          resp, replay=True,
                                          forced_no=work_order_no), True
            if status == 422:
                data = self._safe_json(resp)
                invalid = data.get("invalid_fields") or data.get("fields") or []
                invalid_text = "、".join(str(f) for f in invalid) if invalid else "响应未指明字段"
                raise ItsmFieldInvalid(
                    f"ITSM 字段不合规（HTTP 422）：{invalid_text}；"
                    f"请对照 docs/integration-spec.md §4 字段规范修正后重派"
                )
            if 500 <= status < 600:
                last_error = f"HTTP_{status}"
                if attempt < self._max_retries:
                    self._sleep(self._retry_base_s * (2 ** attempt))
                    continue
                break
            # 其他 4xx（400/401/403/404 等）：显式报错不重试；不回显凭据
            raise ItsmError(f"ITSM 返回 {status}：{resp.text[:200]}（请核对凭据与端点）")

        # 重试耗尽 → 本地待发队列（人工可见、可手动重发）
        pending_id = self._ledger.add_pending_send(
            idempotency_key=key,
            meter_id=meter_id,
            period=period,
            anomaly_type=anomaly_type,
            ticket_body=body_json,
            last_error=last_error,
        )
        self._ledger.add_audit(
            actor="system",
            action="dispatch_pending",
            meter_id=meter_id,
            period=period,
            detail={"pending_send_id": pending_id, "idempotency_key": key,
                    "last_error": last_error, "attempts": self._max_retries + 1},
            reason=f"外发失败（{last_error}），重试耗尽进待发队列",
        )
        raise ItsmRetryExhausted(
            f"ITSM 外发失败（{last_error}），重试 {self._max_retries} 次耗尽，"
            f"已进本地待发队列 #{pending_id}（人工可见，可手动重发 resend_pending）"
        )

    def _save_receipt(
        self,
        key: str,
        body_json: str,
        meter_id: str,
        period: str,
        anomaly_type: str,
        resp: Any,
        *,
        replay: bool,
        forced_no: str = "",
    ) -> Receipt:
        """回执落库：work_order_no、幂等键与本次请求全文一并落台账。"""
        data = self._safe_json(resp)
        work_order_no = forced_no or str(data.get("work_order_no", "")).strip()
        if not work_order_no:
            raise ItsmError(f"ITSM 响应无 work_order_no：{resp.text[:200]}")
        status = str(data.get("status", "accepted" if not replay else "idempotent_hit"))
        receipt = Receipt(
            work_order_no=work_order_no,
            idempotency_key=key,
            status=status,
            meter_id=meter_id,
            period=period,
            anomaly_type=anomaly_type,
            request_body=body_json,
            dispatched_at=datetime.now(CN_TZ),
        )
        self._ledger.save_receipt(receipt)
        self._ledger.add_audit(
            actor="system",
            action="dispatch",
            meter_id=meter_id,
            period=period,
            detail={
                "work_order_no": work_order_no,
                "idempotency_key": key,
                "idempotent_replay": replay,
            },
            reason="",
        )
        return receipt

    @staticmethod
    def _safe_json(resp: Any) -> dict[str, Any]:
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001 —— 响应体非 JSON 时按空处理
            return {}


__all__ = [
    "WORK_ORDER_PATH",
    "DispatchResult",
    "ItsmError",
    "ItsmFieldInvalid",
    "ItsmRetryExhausted",
    "ItsMClient",
    "idempotency_key",
]