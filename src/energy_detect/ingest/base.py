"""取数适配层底座（Task 6）。

三条入站形态（抄表文件投递 / 只读 SQL 视图 / 能源平台 REST）统一产出
:class:`~energy_detect.models.MeterReading`，并共用本模块的：

* :class:`MeterReadingAdapter` —— adapter 协议（``fetch(period, building_code)``）；
* :class:`FetchResult` / :class:`RejectedRow` —— 统一取数结果结构；
* :class:`IngestError` 及其子类 —— 统一异常语义，每个异常带稳定 ``error_code``
  与可读中文提示，覆盖 spec.md「取数形态清单」列出的全部失败路径
  （缺列 / 编码错 / 连不上 / 无 SELECT 权限 / 视图改名 / 401-403 token 过期 /
  404 期间未结算 / 429 限流 / 5xx / 超时 / 部分成功）。

凭据一律从环境变量读取（见 :mod:`energy_detect.config`），本模块不出现任何凭据值。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from ..models import MeterReading

#: 取数通道标记（FetchResult.channel）
CHANNEL_FILE = "file"
CHANNEL_SQL = "sql"
CHANNEL_HTTP = "http"


# ---------------------------------------------------------------------------
# 统一异常语义
# ---------------------------------------------------------------------------


class IngestError(Exception):
    """取数层统一异常基类。

    每个子类带稳定 ``error_code``（供 observability 错误码表统一）与固定中文
    ``message``；构造时可再带 ``detail`` 补充现场信息（文件名 / 列名 / 主机名等）。
    ``str(exc)`` 形如 ``[ERROR_CODE] message：detail``。
    """

    error_code: str = "INGEST_ERROR"
    message: str = "取数失败"

    def __init__(self, detail: str = "") -> None:
        self.detail = detail
        super().__init__(self._render())

    def _render(self) -> str:
        text = f"[{self.error_code}] {self.message}"
        if self.detail:
            text = f"{text}：{self.detail}"
        return text


class FileFormatError(IngestError):
    """抄表文件格式不合法（表头不可识别、类型不支持、空文件等）。"""

    error_code = "INGEST_FILE_FORMAT"
    message = "抄表文件格式不合法"


class MissingColumnError(FileFormatError):
    """缺少必需列。

    继承 :class:`FileFormatError`：对文件投递而言「缺列」就是格式不合法的一种，
    既有竖切回归（``pytest.raises(FileFormatError)``）仍然成立。
    """

    error_code = "INGEST_MISSING_COLUMN"
    message = "抄表文件缺少必需列"


class EncodingError(IngestError):
    """编码既非 utf-8-sig 也非 gb18030，显式报错而不静默按 latin-1 读。"""

    error_code = "INGEST_ENCODING"
    message = "抄表文件编码无法识别"


class DatabaseConnectError(IngestError):
    """连不上能源平台后台库。

    提示只允许出现 DSN 的主机名，绝不回显口令（spec.md 失败恢复纪律）。
    """

    error_code = "INGEST_DB_CONNECT"
    message = "无法连接能源平台数据库"


class PermissionDenied(IngestError):
    """只读账号缺 SELECT 权限。"""

    error_code = "INGEST_PERMISSION_DENIED"
    message = "只读账号缺 SELECT 权限，请信息科授予视图读权限"


class ViewNotFound(IngestError):
    """视图不存在（可能被改名）。同时给出期望视图名与报错中的实际名。"""

    error_code = "INGEST_VIEW_NOT_FOUND"
    message = "能源平台视图不存在（可能已改名），请信息科核对视图名"


class RateLimited(IngestError):
    """HTTP 429 限流，按 Retry-After 退避重试后仍被限。"""

    error_code = "INGEST_RATE_LIMITED"
    message = "能源平台限流（HTTP 429），退避重试后仍被限流"


class Timeout(IngestError):
    """请求超时，按指数退避重试后仍超时。"""

    error_code = "INGEST_TIMEOUT"
    message = "能源平台请求超时，重试后仍未返回"


class PartialResult(IngestError):
    """只取回部分数据，本批不完整，绝不当作完整批次落台账。"""

    error_code = "INGEST_PARTIAL_RESULT"
    message = "仅取回部分数据，本批不完整，不得写入台账"


class TokenExpired(IngestError):
    """HTTP 401/403，token 过期。"""

    error_code = "INGEST_TOKEN_EXPIRED"
    message = "ENERGY_METER_TOKEN 已过期，去设置页更新凭据"


class PeriodNotSettled(IngestError):
    """HTTP 404，该期间未结算。"""

    error_code = "INGEST_PERIOD_NOT_SETTLED"
    message = "该期间未结算"


# ---------------------------------------------------------------------------
# 统一取数结果结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RejectedRow:
    """被拒行：带源行号与拒绝原因，可在界面上按 ``source_row`` 点回原表核对。"""

    source_row: int
    reason: str
    raw: str


@dataclass(frozen=True)
class FetchResult:
    """一次取数的统一结果。

    * ``readings`` —— 解析成功的读数；
    * ``rejected_rows`` —— 被拒行（空值 / 脏行 / 无法强转），带 ``source_row``；
    * ``channel`` —— 取数通道标记（``file`` / ``sql`` / ``http``）；
    * ``partial`` —— 部分成功标记（HTTP 分页中途断时为 True，调用方不得落库）；
    * ``encoding_fallback`` —— SQL 库编码非 UTF-8 且走了 latin-1 回退时为 True；
    * ``meta`` —— 通道附加信息（编码、表头行、checkpoint 等）。
    """

    readings: list[MeterReading] = field(default_factory=list)
    rejected_rows: list[RejectedRow] = field(default_factory=list)
    channel: str = ""
    partial: bool = False
    encoding_fallback: bool = False
    meta: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class MeterReadingAdapter(Protocol):
    """读数 adapter 协议：三条入站形态共用同一取数入口。"""

    channel: str

    def fetch(self, period: str, building_code: str | None = None) -> FetchResult:
        """拉取一个期间（可选按楼栋过滤）的读数。"""
        ...


__all__ = [
    "CHANNEL_FILE",
    "CHANNEL_HTTP",
    "CHANNEL_SQL",
    "DatabaseConnectError",
    "EncodingError",
    "FileFormatError",
    "FetchResult",
    "IngestError",
    "MissingColumnError",
    "MeterReadingAdapter",
    "PartialResult",
    "PeriodNotSettled",
    "PermissionDenied",
    "RateLimited",
    "RejectedRow",
    "Timeout",
    "TokenExpired",
    "ViewNotFound",
]
