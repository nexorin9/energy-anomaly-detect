"""能源平台 HTTP adapter：读能源监测平台 REST（Task 18）。

协议::

    GET {energy_meter_base_url}/api/v1/meter-records?period=&building_code=&cursor=
    Authorization: Bearer $ENERGY_METER_TOKEN

``period`` 必填、``building_code`` 可选；基地址取 ``config.Integration.energy_meter_base_url``
（可被环境变量 ``ENERGY_METER_BASE_URL`` 覆盖），token 一律从环境变量 ``ENERGY_METER_TOKEN``
读取，代码与夹具中不出现真实凭据。

分页游标：按 ``cursor`` 循环拉取，每成功一页落一次 checkpoint（最后成功游标 + 累计条数 +
已取回读数）；中途断可从 checkpoint 续跑且**不重复不漏**；完整取完后清除 checkpoint。
checkpoint 存储可注入（:class:`MemoryCheckpointStore` / :class:`FileCheckpointStore`）。

错误语义（spec.md「取数形态清单 · 正式接口」失败路径全覆盖）：

* 401 / 403 → :class:`~energy_detect.ingest.base.TokenExpired`（「ENERGY_METER_TOKEN 已过期，去设置页更新凭据」）；
* 404 → :class:`~energy_detect.ingest.base.PeriodNotSettled`（「该期间未结算」）；
* 429 → :class:`~energy_detect.ingest.base.RateLimited`，按 ``Retry-After`` 退避重试；
* 5xx / 超时 → 指数退避重试，上限后抛 :class:`~energy_detect.ingest.base.PartialResult` /
  :class:`~energy_detect.ingest.base.Timeout`；
* **部分成功**：前若干页已成功、后页失败时，返回已取回部分 + ``partial=True`` 标记
  （并保留 checkpoint 供续跑）；**绝不把部分数据当完整批次写入台账**——调用方见
  ``FetchResult.partial`` 为真即不得落库。

所有失败分支都带非零 ``error_code`` 与可读中文提示，绝不返回静默空列表。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Protocol

import httpx

from ..models import MeterReading
from .base import (
    CHANNEL_HTTP,
    FetchResult,
    IngestError,
    PartialResult,
    PeriodNotSettled,
    RateLimited,
    RejectedRow,
    Timeout,
    TokenExpired,
)
from .mapping import build_meter_reading

#: meter-records 资源路径
RECORDS_PATH = "/api/v1/meter-records"

#: 可重试的瞬时错误（部分成功语义只对这类生效）
_TRANSIENT_ERRORS = (RateLimited, Timeout, PartialResult)


# ---------------------------------------------------------------------------
# checkpoint 存储（可注入）
# ---------------------------------------------------------------------------


class CheckpointStore(Protocol):
    """分页断点存储：按 key 保存 / 读取 / 清除一次拉数的进度。"""

    def load(self, key: str) -> dict[str, Any] | None: ...

    def save(self, key: str, data: dict[str, Any]) -> None: ...

    def clear(self, key: str) -> None: ...


class MemoryCheckpointStore:
    """内存 checkpoint（测试与单次运行用）。"""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}

    def load(self, key: str) -> dict[str, Any] | None:
        return self._data.get(key)

    def save(self, key: str, data: dict[str, Any]) -> None:
        self._data[key] = data

    def clear(self, key: str) -> None:
        self._data.pop(key, None)


class FileCheckpointStore:
    """文件 checkpoint：单个 JSON 文件，原子写回（生产常驻拉数用）。"""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def _read_all(self) -> dict[str, Any]:
        if not self._path.exists():
            return {}
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}

    def load(self, key: str) -> dict[str, Any] | None:
        return self._read_all().get(key)

    def save(self, key: str, data: dict[str, Any]) -> None:
        all_data = self._read_all()
        all_data[key] = data
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(all_data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)

    def clear(self, key: str) -> None:
        all_data = self._read_all()
        if key in all_data:
            all_data.pop(key)
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(all_data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._path)


# ---------------------------------------------------------------------------
# 读数 ↔ checkpoint 字典互转
# ---------------------------------------------------------------------------


def _reading_to_dict(r: MeterReading) -> dict[str, Any]:
    return {
        "meter_id": r.meter_id,
        "building_code": r.building_code,
        "dept_code": r.dept_code,
        "energy_type": r.energy_type,
        "unit": r.unit,
        "read_ts": r.read_ts.isoformat(),
        "cum_value": r.cum_value,
        "period_value": r.period_value,
        "multiplier": r.multiplier,
        "meter_model": r.meter_model,
        "status": r.status,
        "source_row": r.source_row,
        "flags": list(r.flags),
    }


def _dict_to_reading(d: dict[str, Any]) -> MeterReading:
    return MeterReading(
        meter_id=d["meter_id"],
        building_code=d["building_code"],
        dept_code=d["dept_code"],
        energy_type=d["energy_type"],
        unit=d["unit"],
        read_ts=datetime.fromisoformat(d["read_ts"]),
        cum_value=d["cum_value"],
        period_value=d["period_value"],
        multiplier=d["multiplier"],
        meter_model=d["meter_model"],
        status=d["status"],
        source_row=d["source_row"],
        flags=tuple(d["flags"]),
    )


# ---------------------------------------------------------------------------
# HTTP adapter
# ---------------------------------------------------------------------------


class HttpMeterReadingAdapter:
    """能源平台 REST adapter：实现 :class:`~energy_detect.ingest.base.MeterReadingAdapter`。"""

    channel = CHANNEL_HTTP

    def __init__(
        self,
        base_url: str = "",
        token: str = "",
        *,
        client: httpx.Client | None = None,
        checkpoint: CheckpointStore | None = None,
        timeout: float = 10.0,
        max_retries: int = 3,
        base_delay: float = 0.5,
        backoff_factor: float = 2.0,
        max_delay: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._base_url = (base_url or "").strip()
        self._token = (token or "").strip()
        self._client = client or httpx.Client()
        self._owns_client = client is None
        self._checkpoint = checkpoint
        self._timeout = timeout
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._backoff_factor = backoff_factor
        self._max_delay = max_delay
        self._sleep = sleep

    # -- 资源释放 ---------------------------------------------------------

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "HttpMeterReadingAdapter":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- 配置解析 ---------------------------------------------------------

    def _resolve_base_url(self) -> str:
        if self._base_url:
            return self._base_url.rstrip("/")
        env = os.environ.get("ENERGY_METER_BASE_URL", "").strip()
        if env:
            return env.rstrip("/")
        try:
            from ..config import load_app_config

            cfg = load_app_config().integration.energy_meter_base_url
            if cfg and cfg.strip():
                return cfg.strip().rstrip("/")
        except Exception:
            pass
        return ""

    def _resolve_token(self) -> str:
        if self._token:
            return self._token
        return os.environ.get("ENERGY_METER_TOKEN", "").strip()

    @staticmethod
    def _checkpoint_key(period: str, building_code: str | None) -> str:
        return f"{period}|{(building_code or '').strip()}"

    # -- 取数主流程 -------------------------------------------------------

    def fetch(self, period: str, building_code: str | None = None) -> FetchResult:
        want_period = (period or "").strip()
        if not want_period:
            raise IngestError("HTTP 取数 period 为必填参数，请给出抄表期间（如 2026-10）")
        base_url = self._resolve_base_url()
        if not base_url:
            raise IngestError(
                "未配置能源平台基地址：请设置 config.Integration.energy_meter_base_url "
                "或环境变量 ENERGY_METER_BASE_URL"
            )
        token = self._resolve_token()
        if not token:
            raise IngestError(
                "缺少凭据环境变量 ENERGY_METER_TOKEN：请信息科在系统环境变量中配置平台只读 token"
            )

        url = f"{base_url}{RECORDS_PATH}"
        headers = {"Authorization": f"Bearer {token}"}
        key = self._checkpoint_key(want_period, building_code)

        readings: list[MeterReading] = []
        rejected: list[RejectedRow] = []
        cursor: str | None = None

        # 续跑：若已有 checkpoint，从最后成功游标接着拉，不重复不漏
        state = self._checkpoint.load(key) if self._checkpoint else None
        resume_cursor: str | None = None
        if state and state.get("readings"):
            readings = [_dict_to_reading(d) for d in state["readings"]]
            rejected = [
                RejectedRow(source_row=rj["source_row"], reason=rj["reason"], raw=rj["raw"])
                for rj in state.get("rejected_rows", [])
            ]
            resume_cursor = state.get("next_cursor") or None
            cursor = resume_cursor

        try:
            while True:
                params: dict[str, Any] = {"period": want_period}
                if building_code and building_code.strip():
                    params["building_code"] = building_code.strip()
                if cursor:
                    params["cursor"] = cursor
                data = self._request_page(url, params, headers)
                items = data.get("items")
                if not isinstance(items, list):
                    raise IngestError("能源平台返回的 JSON 缺少 items 列表")
                next_cursor = data.get("next_cursor")

                base_row = len(readings) + len(rejected) + 1
                for offset, item in enumerate(items):
                    reading, rej = self._record_to_reading(item, base_row + offset)
                    if reading is not None:
                        readings.append(reading)
                    if rej is not None:
                        rejected.append(rej)

                # 每成功一页落 checkpoint（最后成功游标 + 累计条数 + 已取回读数）
                if self._checkpoint:
                    self._checkpoint.save(
                        key,
                        {
                            "next_cursor": next_cursor,
                            "count": len(readings),
                            "readings": [_reading_to_dict(r) for r in readings],
                            "rejected_rows": [
                                {"source_row": rj.source_row, "reason": rj.reason, "raw": rj.raw}
                                for rj in rejected
                            ],
                        },
                    )

                if not next_cursor:
                    break
                cursor = str(next_cursor)
        except _TRANSIENT_ERRORS as exc:
            if readings:
                # 部分成功：保留 checkpoint 供续跑，返回已取回部分 + partial 标记
                return FetchResult(
                    readings=readings,
                    rejected_rows=rejected,
                    channel=CHANNEL_HTTP,
                    partial=True,
                    meta={
                        "error_code": exc.error_code,
                        "error": str(exc),
                        "resumable": True,
                    },
                )
            raise

        # 完整取完 → 清除 checkpoint
        if self._checkpoint:
            self._checkpoint.clear(key)
        return FetchResult(
            readings=readings,
            rejected_rows=rejected,
            channel=CHANNEL_HTTP,
            partial=False,
            meta={"url": url, "resumed_from": resume_cursor},
        )

    # -- 单页请求（含重试退避） -------------------------------------------

    def _request_page(self, url: str, params: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        delay = self._base_delay
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                resp = self._client.get(url, params=params, headers=headers, timeout=self._timeout)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                if attempt >= self._max_retries:
                    raise Timeout(
                        f"请求 {url} 超时（{type(exc).__name__}），已重试 {attempt} 次"
                    ) from None
                self._sleep(min(delay, self._max_delay))
                delay *= self._backoff_factor
                continue

            status = resp.status_code
            if status in (401, 403):
                raise TokenExpired(f"HTTP {status}，period={params.get('period')}")
            if status == 404:
                raise PeriodNotSettled(f"HTTP 404，period={params.get('period')} 在能源平台无读数记录")
            if status == 429:
                if attempt >= self._max_retries:
                    raise RateLimited(f"HTTP 429，已重试 {attempt} 次仍被限流")
                self._sleep(self._retry_after_seconds(resp.headers, delay))
                delay *= self._backoff_factor
                continue
            if 500 <= status < 600:
                last_error = IngestError(f"HTTP {status}")
                if attempt >= self._max_retries:
                    raise PartialResult(f"HTTP {status}，已重试 {attempt} 次仍失败")
                self._sleep(min(delay, self._max_delay))
                delay *= self._backoff_factor
                continue
            if status >= 400:
                raise IngestError(f"能源平台返回 HTTP {status}：{resp.text[:200]}")

            try:
                data = resp.json()
            except (json.JSONDecodeError, ValueError) as exc:
                raise IngestError(f"能源平台返回的 JSON 无法解析：{exc}") from None
            if not isinstance(data, dict):
                raise IngestError("能源平台返回的 JSON 顶层不是对象")
            return data

        # 理论不可达（循环内必然 return 或 raise）
        raise PartialResult(f"请求 {url} 失败：{last_error}")

    @staticmethod
    def _retry_after_seconds(headers: httpx.Headers, fallback: float) -> float:
        raw = headers.get("Retry-After")
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        return fallback

    # -- 记录映射 ---------------------------------------------------------

    @staticmethod
    def _record_to_reading(item: Any, fallback_source_row: int) -> tuple[MeterReading | None, RejectedRow | None]:
        if not isinstance(item, dict):
            return None, RejectedRow(fallback_source_row, f"记录不是对象：{item!r}", str(item))
        raw_text = " | ".join(f"{k}={v}" for k, v in item.items() if v is not None and str(v).strip() != "")
        source_row = item.get("source_row")
        try:
            source_row_int = int(source_row) if source_row is not None else fallback_source_row
        except (TypeError, ValueError):
            source_row_int = fallback_source_row
        return build_meter_reading(
            meter_id=item.get("meter_id"),
            building_code=item.get("building_code"),
            dept_code=item.get("dept_code"),
            unit_raw=item.get("unit"),
            cum_raw=item.get("cum_value"),
            period_raw=item.get("period_value"),
            read_ts_raw=item.get("read_ts"),
            multiplier_raw=item.get("multiplier"),
            status_raw=item.get("status"),
            meter_model=item.get("meter_model"),
            source_row=source_row_int,
            raw_text=raw_text,
            energy_type_raw=item.get("energy_type"),
        )


__all__ = [
    "RECORDS_PATH",
    "CheckpointStore",
    "FileCheckpointStore",
    "HttpMeterReadingAdapter",
    "MemoryCheckpointStore",
]
