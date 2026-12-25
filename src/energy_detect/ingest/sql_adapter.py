"""只读 SQL 视图 adapter：读能源平台后台库（Task 17）。

对端是院内能源监测平台的后台库（Oracle / MySQL），**读方向**：本模块只发出
``SELECT`` 查询，源码中不出现任何写侧语句（增 / 删 / 改 / 建表等一律没有），
连接也按只读用途使用。凭据一律从环境变量读取：``ENERGY_DB_DSN`` /
``ENERGY_DB_USER`` / ``ENERGY_DB_PASSWORD``（只读账号），代码与夹具中不出现
真实凭据。

查询形态::

    SELECT ... FROM {view} WHERE period = ? [AND building_code = ?]

视图名可配（``view_name`` 参数），默认取 ``config.Integration.meter_view``。

失败路径（spec.md「取数形态清单 · 只读 SQL 视图」）：

* 连不上 → :class:`~energy_detect.ingest.base.DatabaseConnectError`，提示只
  显示 DSN 的主机名，**绝不回显口令**；
* 只读账号缺 SELECT 权限 → :class:`~energy_detect.ingest.base.PermissionDenied`
  （「只读账号缺 SELECT 权限，请信息科授予视图读权限」）；
* 视图改名（对象不存在）→ :class:`~energy_detect.ingest.base.ViewNotFound`，
  同时给出期望视图名与报错中的实际名，供信息科对照；
* ``cum_value`` / ``period_value`` 以 VARCHAR 入库 → 安全强转（去千分位逗号、
  全角数字容错），非法值进 ``rejected_rows`` 带 ``source_row``，**不静默置 0**；
* 库编码非 UTF-8 → 按驱动返回的原始字节解码，失败用 latin-1 回退并在批次标
  ``encoding_fallback``。

生产路径用 pyodbc 连接 DSN；测试经 ``connection_factory`` 注入 sqlite3 替身库。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from ..models import MeterReading
from .base import (
    CHANNEL_SQL,
    DatabaseConnectError,
    FetchResult,
    IngestError,
    PermissionDenied,
    RejectedRow,
    ViewNotFound,
)
from .mapping import build_meter_reading

#: 默认视图名（config.Integration.meter_view 缺省回退值）
DEFAULT_VIEW = "v_energy_meter_reading"

#: 连接工厂签名：(dsn, user, password) -> DB-API connection
ConnectionFactory = Callable[[str, str, str], Any]

#: 视图名只允许字母数字下划线（防注入；视图名来自配置而非用户输入，仍做白名单校验）
_VIEW_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: 驱动报错里「对象不存在」的关键字（Oracle / MySQL / sqlite 方言）
_OBJECT_MISSING_TOKENS = (
    "no such table",
    "no such view",
    "does not exist",
    "ora-00942",
    "ora-01430",
    "invalid object name",
    "对象不存在",
)

#: 驱动报错里「缺权限」的关键字
_PERMISSION_TOKENS = (
    "permission denied",
    "permission",
    "unauthorized",
    "insufficient privilege",
    "insufficient privileges",
    "ora-01031",
    "access denied",
    "无权限",
    "缺权限",
)


def dsn_host(dsn: str) -> str:
    """从 DSN 提取主机名，**只取 host 段**，绝不带出口令或完整连接串。

    兼容 ``host:port/service``、``host``、``SERVER=host,1433;...`` 等写法。
    """
    text = (dsn or "").strip()
    if not text:
        return "(空 DSN)"
    # 连接串样式：取 SERVER= 后的主机段
    m = re.search(r"SERVER\s*=\s*([^;,]+)", text, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    # 冒号 / 分号 / 斜杠 / 逗号前的第一段即主机
    head = re.split(r"[:;,/]", text, 1)[0].strip()
    return head or "(未知主机)"


def load_db_credentials() -> tuple[str, str, str]:
    """从环境变量读只读库凭据；缺任何一个都显式报错并点名缺失变量。"""
    names = ("ENERGY_DB_DSN", "ENERGY_DB_USER", "ENERGY_DB_PASSWORD")
    missing = [n for n in names if not os.environ.get(n, "").strip()]
    if missing:
        raise IngestError(
            "SQL 视图取数缺少凭据环境变量：" + "、".join(missing)
            + "。凭据一律从环境变量读取，请信息科配置只读账号后重试"
        )
    return (
        os.environ["ENERGY_DB_DSN"].strip(),
        os.environ["ENERGY_DB_USER"].strip(),
        os.environ["ENERGY_DB_PASSWORD"].strip(),
    )


def pyodbc_connection_factory(dsn: str, user: str, password: str) -> Any:
    """生产路径：用 pyodbc 连接 DSN（只读账号）。

    驱动名可用 ``ENERGY_DB_DRIVER`` 覆盖（默认 ``SQL Server``）；院内若是
    Oracle / MySQL，由信息科在环境变量里给出对应 ODBC 驱动。
    """
    import pyodbc  # 延迟导入：未注入 connection_factory 的测试无需安装 pyodbc

    driver = os.environ.get("ENERGY_DB_DRIVER", "").strip() or "SQL Server"
    conn_str = f"DRIVER={{{driver}}};SERVER={dsn};UID={user};PWD={password}"
    return pyodbc.connect(conn_str)


@dataclass
class _DecodeState:
    """一次 fetch 内的解码状态：是否触发过 latin-1 回退。"""

    encoding_fallback: bool = False
    notes: list[str] = field(default_factory=list)


def _decode_cell(value: Any, state: _DecodeState) -> Any:
    """驱动可能返回原始字节（库编码非 UTF-8）：先按 utf-8 解，失败 latin-1 回退并打标。"""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            state.encoding_fallback = True
            return raw.decode("latin-1")
    return value


def _extract_object_name(text: str) -> str:
    """从「对象不存在」报错里尽量抽出实际对象名，供信息科对照。"""
    m = re.search(r"no such (?:table|view)\s*:\s*([^\s'\"]+)", text, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"['\"“]([A-Za-z_][A-Za-z0-9_]*)['\"”]", text)
    if m:
        return m.group(1)
    return ""


def _coerce_source_row(value: Any, fallback: int) -> int:
    """source_row 元数据列安全转 int；缺失或非法时退回行序号。"""
    if value is None or isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else fallback
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return fallback


class SqlViewAdapter:
    """只读 SQL 视图 adapter：实现 :class:`~energy_detect.ingest.base.MeterReadingAdapter`。

    ``connection_factory`` 可注入（测试用 sqlite3 替身）；缺省走 pyodbc + 环境变量凭据。
    """

    channel = CHANNEL_SQL

    def __init__(
        self,
        connection_factory: ConnectionFactory | None = None,
        view_name: str = "",
        dsn: str = "",
        user: str = "",
        password: str = "",
    ) -> None:
        self._connection_factory = connection_factory
        self._view_name = (view_name or "").strip()
        self._dsn = (dsn or "").strip()
        self._user = (user or "").strip()
        self._password = (password or "").strip()

    # -- 配置解析 ---------------------------------------------------------

    def resolve_view(self) -> str:
        """视图名：构造参数优先，其次 config.Integration.meter_view，最后默认值。"""
        if self._view_name:
            return self._view_name
        try:
            from ..config import load_app_config

            configured = load_app_config().integration.meter_view
            if configured and configured.strip():
                return configured.strip()
        except Exception:  # 配置不可读时退回默认视图名，不阻断取数
            pass
        return DEFAULT_VIEW

    def _resolve_credentials(self) -> tuple[str, str, str]:
        dsn = os.environ.get("ENERGY_DB_DSN", "").strip() or self._dsn
        user = os.environ.get("ENERGY_DB_USER", "").strip() or self._user
        password = os.environ.get("ENERGY_DB_PASSWORD", "").strip() or self._password
        return dsn, user, password

    # -- 取数主流程 -------------------------------------------------------

    def fetch(self, period: str, building_code: str | None = None) -> FetchResult:
        want_period = (period or "").strip()
        if not want_period:
            raise IngestError("SQL 视图取数 period 为必填参数，请给出抄表期间（如 2026-10）")

        view = self.resolve_view()
        if not _VIEW_NAME_RE.match(view):
            raise IngestError(
                f"视图名不合法：{view!r}（只允许字母、数字、下划线），请检查 config.Integration.meter_view"
            )

        factory = self._connection_factory
        if factory is None:
            # 生产路径：凭据必须齐自环境变量，缺任何一个都显式报错
            dsn, user, password = load_db_credentials()
            factory = pyodbc_connection_factory
        else:
            dsn, user, password = self._resolve_credentials()

        host = dsn_host(dsn)
        conn = self._connect(factory, dsn, user, password, host)
        try:
            col_names, raw_rows = self._query(conn, view, want_period, building_code)
        finally:
            try:
                conn.close()
            except Exception:
                pass

        state = _DecodeState()
        readings: list[MeterReading] = []
        rejected: list[RejectedRow] = []
        for idx, raw in enumerate(raw_rows, start=1):
            row = {name: _decode_cell(val, state) for name, val in zip(col_names, raw)}
            source_row = _coerce_source_row(row.get("source_row"), idx)
            raw_text = " | ".join(
                str(v) for v in row.values() if v is not None and str(v).strip() != ""
            )
            reading, rej = build_meter_reading(
                meter_id=row.get("meter_id"),
                building_code=row.get("building_code"),
                dept_code=row.get("dept_code"),
                unit_raw=row.get("unit"),
                cum_raw=row.get("cum_value"),
                period_raw=row.get("period_value"),
                read_ts_raw=row.get("read_ts"),
                multiplier_raw=row.get("multiplier"),
                status_raw=row.get("status"),
                meter_model=row.get("meter_model"),
                source_row=source_row,
                raw_text=raw_text,
                energy_type_raw=row.get("energy_type"),
            )
            if reading is not None:
                readings.append(reading)
            if rej is not None:
                rejected.append(rej)

        return FetchResult(
            readings=readings,
            rejected_rows=rejected,
            channel=CHANNEL_SQL,
            partial=False,
            encoding_fallback=state.encoding_fallback,
            meta={"view": view, "dsn_host": host, "row_count": len(raw_rows)},
        )

    # -- 连接与查询 -------------------------------------------------------

    def _connect(
        self, factory: ConnectionFactory, dsn: str, user: str, password: str, host: str
    ) -> Any:
        try:
            return factory(dsn, user, password)
        except Exception as exc:
            # 只暴露主机名与异常类型；原始异常文本可能回显口令，绝不外泄
            raise DatabaseConnectError(
                f"无法连接数据库主机 {host}（驱动异常类型：{type(exc).__name__}），"
                "请信息科检查网络与数据库服务状态"
            ) from None

    def _query(
        self, conn: Any, view: str, period: str, building_code: str | None
    ) -> tuple[list[str], list[tuple]]:
        sql = f"SELECT * FROM {view} WHERE period = ?"
        args: list[Any] = [period]
        want_building = (building_code or "").strip()
        if want_building:
            sql += " AND building_code = ?"
            args.append(want_building)
        try:
            cur = conn.cursor()
            cur.execute(sql, args)
            if cur.description is None:
                return [], []
            col_names = [str(d[0]).lower() for d in cur.description]
            return col_names, list(cur.fetchall())
        except Exception as exc:
            self._raise_mapped_query_error(exc, view)
            raise  # pragma: no cover —— _raise_mapped_query_error 必然抛出

    @staticmethod
    def _raise_mapped_query_error(exc: Exception, view: str) -> None:
        text = str(exc)
        low = text.lower()
        if any(tok in low for tok in _OBJECT_MISSING_TOKENS):
            actual = _extract_object_name(text)
            raise ViewNotFound(
                f"期望视图名：{view}；报错中的实际名：{actual or '（报错未含对象名）'}；"
                f"驱动报错：{text}"
            ) from None
        if any(tok in low for tok in _PERMISSION_TOKENS):
            raise PermissionDenied(
                f"视图 {view}：{text}"
            ) from None
        raise IngestError(f"SQL 视图查询失败：{text}") from None


__all__ = [
    "DEFAULT_VIEW",
    "SqlViewAdapter",
    "dsn_host",
    "load_db_credentials",
    "pyodbc_connection_factory",
]
