"""入站取数层。

三条入站形态（抄表文件投递 / 只读 SQL 视图 / 能源平台 REST）统一产出
``MeterReading``，共用 :mod:`energy_detect.ingest.base` 的 adapter 协议与统一
异常语义、:mod:`energy_detect.ingest.mapping` 的字段映射与安全强转，保证同一样例
走三条路得到逐字段相等的结构（:mod:`energy_detect.ingest.conformance` 机检）。
"""

from .base import (
    CHANNEL_FILE,
    CHANNEL_HTTP,
    CHANNEL_SQL,
    DatabaseConnectError,
    EncodingError,
    FileFormatError,
    FetchResult,
    IngestError,
    MeterReadingAdapter,
    MissingColumnError,
    PartialResult,
    PeriodNotSettled,
    PermissionDenied,
    RateLimited,
    RejectedRow,
    Timeout,
    TokenExpired,
    ViewNotFound,
)
from .file_adapter import FileMeterReadingAdapter, read_meter_readings
from .http_adapter import HttpMeterReadingAdapter
from .sql_adapter import SqlViewAdapter

__all__ = [
    "CHANNEL_FILE",
    "CHANNEL_HTTP",
    "CHANNEL_SQL",
    "DatabaseConnectError",
    "EncodingError",
    "FileFormatError",
    "FileMeterReadingAdapter",
    "FetchResult",
    "HttpMeterReadingAdapter",
    "IngestError",
    "MeterReadingAdapter",
    "MissingColumnError",
    "PartialResult",
    "PeriodNotSettled",
    "PermissionDenied",
    "RateLimited",
    "RejectedRow",
    "SqlViewAdapter",
    "Timeout",
    "TokenExpired",
    "ViewNotFound",
    "read_meter_readings",
]
