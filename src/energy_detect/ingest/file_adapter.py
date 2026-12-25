"""抄表文件投递 adapter（xlsx / csv）。

动力科月度抄表 xlsx 的真实形态与处理口径：

* 表头跨两行（第一行分组标题、第二行字段名），字段名行需按合并单元格展开后判定
* 楼栋分组用纵向合并单元格，需向下填充
* 单位列混用 kWh / m3 / t
* 倍率列可能缺失，缺失按 1 并在该条读数上标 ``metric_unset``
* 编码可能是 utf-8-sig 或 gb18030（生僻字楼栋名在 GBK 下不可编码）
* 空值行与无法解析的行进 ``rejected_rows``，不进读数
* 分表行与汇总行并存时只保留明细行（汇总行进 ``rejected_rows``）

Task 1 落地竖切所需能力；Task 6 重构为继承 :mod:`energy_detect.ingest.base` 的
adapter 协议（:class:`FileMeterReadingAdapter`）与统一异常语义
（:class:`~energy_detect.ingest.base.MissingColumnError` /
:class:`~energy_detect.ingest.base.EncodingError`），字段级变换与 SQL / HTTP
adapter 共用 :mod:`energy_detect.ingest.mapping`，保证三路 conformance。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..models import MeterReading
from .base import (
    CHANNEL_FILE,
    EncodingError,
    FileFormatError,
    FetchResult,
    IngestError,
    MissingColumnError,
    RejectedRow,
)
from .mapping import SUMMARY_METER_IDS, build_meter_reading

# 向后兼容重导出（Task 1 起这些名字就在本模块命名空间里）
__all__ = [
    "COLUMN_ALIASES",
    "EncodingError",
    "FileFormatError",
    "FileMeterReadingAdapter",
    "FileReadResult",
    "MissingColumnError",
    "RejectedRow",
    "SUMMARY_METER_IDS",
    "detect_encoding",
    "group_by_meter",
    "read_meter_readings",
]

#: 抄表表字段名 → 内部字段名
COLUMN_ALIASES: dict[str, str] = {
    "楼栋": "building_code",
    "楼栋名称": "building_code",
    "科室": "dept_code",
    "科室名称": "dept_code",
    "使用单位": "dept_code",
    "表计编号": "meter_id",
    "表号": "meter_id",
    "表计型号": "meter_model",
    "表底读数": "cum_value",
    "累计读数": "cum_value",
    "本期用量": "period_value",
    "用量": "period_value",
    "单位": "unit",
    "倍率": "multiplier",
    "抄表状态": "status",
    "状态": "status",
    "抄表人": "reader",
    "抄表日期": "read_ts",
    "抄表时间": "read_ts",
    "日期": "read_ts",
}

#: 表头搜索范围（前若干行内找字段名行）
HEADER_SEARCH_ROWS = 6


@dataclass(frozen=True)
class FileReadResult(FetchResult):
    """一次文件读取的结果：读数 + 被拒行 + 文件专属元信息。

    继承 :class:`~energy_detect.ingest.base.FetchResult`（统一协议结果），
    额外携带编码与表头定位信息；``readings`` / ``rejected_rows`` 保持 Task 1
    的 tuple 形态。
    """

    readings: tuple[MeterReading, ...] = ()
    rejected_rows: tuple[RejectedRow, ...] = ()
    encoding: str = ""
    header_row: int = 0
    data_start_row: int = 0


def detect_encoding(raw: bytes, filename: str = "") -> str:
    """探测抄表文件编码：先 utf-8-sig，再 gb18030，都失败则显式报错。

    绝不静默按 latin-1 读——生僻字楼栋名在 latin-1 下会变成问号，脏数据
    会一路混进台账。报错时指出文件名，供投递人定位是哪一份文件。
    """
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        return encoding
    who = f"文件 {filename}" if filename else "文件"
    raise EncodingError(
        f"{who}既不是 utf-8-sig 也不是 gb18030，"
        "请确认导出编码或转存为 utf-8 后重投"
    )


def _expand_merged_rows(rows: list[list[Any]], merged: Sequence[dict[str, Any]]) -> list[list[Any]]:
    """把纵向合并单元格的取值向下填充。

    openpyxl 只在合并区左上角保留值，其余单元格为 None；抄表表的楼栋分组
    正是这种纵向合并，不填充就会丢掉楼栋归属。横向合并（同一行内多列共用
    一个标题）保持原样——字段名行本身按「分组名 + 叶子名」逐列判定。
    """
    grid = [list(r) for r in rows]
    for rng in merged:
        min_row, max_row = rng["min_row"], rng["max_row"]
        min_col, max_col = rng["min_col"], rng["max_col"]
        if min_row == max_row:
            continue  # 横向合并：不向下填充
        head = grid[min_row - 1][min_col - 1]
        if head is None:
            continue
        for r in range(min_row, max_row + 1):
            for c in range(min_col, max_col + 1):
                if grid[r - 1][c - 1] is None:
                    grid[r - 1][c - 1] = head
    return grid


def _effective_row(grid: list[list[Any]], row_idx: int) -> list[Any]:
    """取某行的有效值（横向合并区取左上角值）。"""
    return grid[row_idx - 1]


def _alias_hits(row: Sequence[Any]) -> int:
    """统计该行里能对上已知抄表字段名的单元格数。"""
    hits = 0
    for value in row:
        if value is None:
            continue
        if not isinstance(value, str):
            continue
        if value.strip() in COLUMN_ALIASES:
            hits += 1
    return hits


def _find_header_row(grid: list[list[Any]]) -> int:
    """定位字段名行。

    判定口径：前 ``HEADER_SEARCH_ROWS`` 行内，取「能对上已知抄表字段名最多」
    的那一行；表头跨两行时，分组标题行与字段名行都可能有命中，此时字段名行
    命中更多，取它。标题行（命中 0）与数据行（含数字/日期）自然被排除。
    """
    limit = min(HEADER_SEARCH_ROWS, len(grid))
    best_row = 0
    best_hits = 0
    for r in range(1, limit + 1):
        row = _effective_row(grid, r)
        hits = _alias_hits(row)
        if hits > best_hits:
            best_hits, best_row = hits, r
    if best_hits < 3:
        raise FileFormatError("前几行内未找到可识别的表头（字段名行），至少需要 3 个已知抄表字段名")
    return best_row


def _column_mapping(header_row: Sequence[Any]) -> dict[str, int]:
    """把抄表表头映射成内部字段名 → 列号；缺必需列时显式 ``MissingColumnError``。"""
    mapping: dict[str, int] = {}
    for idx, raw in enumerate(header_row):
        if raw is None:
            continue
        name = str(raw).strip()
        field = COLUMN_ALIASES.get(name)
        if field and field not in mapping:
            mapping[field] = idx
    missing = [
        key
        for key in ("meter_id", "cum_value", "period_value", "unit", "read_ts")
        if key not in mapping
    ]
    if missing:
        raise MissingColumnError(
            "、".join(missing) + f"（已识别列：{'、'.join(sorted(mapping))}）"
        )
    return mapping


def _row_to_reading(
    row: Sequence[Any],
    mapping: dict[str, int],
    source_row: int,
) -> tuple[MeterReading | None, RejectedRow | None]:
    """把一行抄表记录转成 ``MeterReading``，失败时给出可点回的被拒行。

    字段级变换委托 :func:`energy_detect.ingest.mapping.build_meter_reading`，
    与 SQL / HTTP adapter 共用同一口径。
    """
    raw_text = " | ".join(str(v) for v in row if v is not None and str(v).strip() != "")

    def cell(field: str) -> Any:
        idx = mapping.get(field)
        if idx is None or idx >= len(row):
            return None
        return row[idx]

    return build_meter_reading(
        meter_id=cell("meter_id"),
        building_code=cell("building_code"),
        dept_code=cell("dept_code"),
        unit_raw=cell("unit"),
        cum_raw=cell("cum_value"),
        period_raw=cell("period_value"),
        read_ts_raw=cell("read_ts"),
        multiplier_raw=cell("multiplier"),
        status_raw=cell("status"),
        meter_model=cell("meter_model"),
        source_row=source_row,
        raw_text=raw_text,
    )


def _read_xlsx(path: Path) -> FileReadResult:
    from openpyxl import load_workbook

    wb = load_workbook(path, data_only=True, read_only=False)
    try:
        ws = wb.worksheets[0]
        raw_rows = [
            [cell.value for cell in row]
            for row in ws.iter_rows(min_row=1, max_row=ws.max_row, max_col=ws.max_column)
        ]
        merged = [
            {
                "min_row": rng.min_row,
                "max_row": rng.max_row,
                "min_col": rng.min_col,
                "max_col": rng.max_col,
            }
            for rng in ws.merged_cells.ranges
        ]
    finally:
        wb.close()

    grid = _expand_merged_rows(raw_rows, merged)
    header_row = _find_header_row(grid)
    mapping = _column_mapping(_effective_row(grid, header_row))

    readings: list[MeterReading] = []
    rejected: list[RejectedRow] = []
    for r in range(header_row + 1, len(grid) + 1):
        row = _effective_row(grid, r)
        if all(v is None or str(v).strip() == "" for v in row):
            continue
        reading, rej = _row_to_reading(row, mapping, r)
        if reading is not None:
            readings.append(reading)
        elif rej is not None:
            rejected.append(rej)
    return FileReadResult(
        readings=tuple(readings),
        rejected_rows=tuple(rejected),
        channel=CHANNEL_FILE,
        encoding="xlsx(utf-8-xml)",
        header_row=header_row,
        data_start_row=header_row + 1,
        meta={"source": str(path)},
    )


def _read_csv(path: Path, encoding: str) -> FileReadResult:
    text = path.read_bytes().decode(encoding)
    grid = [list(r) for r in csv.reader(io.StringIO(text))]
    if not grid:
        raise FileFormatError("抄表 csv 为空")
    header_row = _find_header_row(grid)
    mapping = _column_mapping(grid[header_row - 1])

    readings: list[MeterReading] = []
    rejected: list[RejectedRow] = []
    for r in range(header_row + 1, len(grid) + 1):
        row = grid[r - 1]
        if all(v is None or str(v).strip() == "" for v in row):
            continue
        reading, rej = _row_to_reading(row, mapping, r)
        if reading is not None:
            readings.append(reading)
        elif rej is not None:
            rejected.append(rej)
    return FileReadResult(
        readings=tuple(readings),
        rejected_rows=tuple(rejected),
        channel=CHANNEL_FILE,
        encoding=encoding,
        header_row=header_row,
        data_start_row=header_row + 1,
        meta={"source": str(path)},
    )


def read_meter_readings(path: str | Path) -> FileReadResult:
    """读取一份抄表投递文件，返回统一结构的读数与被拒行。

    支持 ``.xlsx`` 与 ``.csv``；csv 自动探测 utf-8-sig / gb18030。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"抄表文件不存在：{p}")
    suffix = p.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        return _read_xlsx(p)
    if suffix == ".csv":
        encoding = detect_encoding(p.read_bytes(), filename=p.name)
        return _read_csv(p, encoding)
    raise FileFormatError(f"不支持的抄表文件类型：{suffix}（支持 .xlsx / .csv）")


class FileMeterReadingAdapter:
    """文件投递 adapter：实现 :class:`~energy_detect.ingest.base.MeterReadingAdapter`。

    构造时绑定一份投递文件（``.xlsx`` / ``.csv``）；``fetch(period)`` 读取并解析，
    按期间（可选按楼栋）过滤后返回统一 :class:`~energy_detect.ingest.base.FetchResult`。
    """

    channel = CHANNEL_FILE

    def __init__(self, source: str | Path) -> None:
        self.source = Path(source)

    def fetch(self, period: str, building_code: str | None = None) -> FetchResult:
        result = read_meter_readings(self.source)
        readings = list(result.readings)
        want_period = (period or "").strip()
        if want_period:
            readings = [r for r in readings if r.period == want_period]
        want_building = (building_code or "").strip()
        if want_building:
            readings = [r for r in readings if r.building_code == want_building]
        return FileReadResult(
            readings=tuple(readings),
            rejected_rows=result.rejected_rows,
            channel=result.channel,
            encoding=result.encoding,
            header_row=result.header_row,
            data_start_row=result.data_start_row,
            meta=dict(result.meta),
        )


def group_by_meter(readings: Iterable[MeterReading]) -> dict[str, list[MeterReading]]:
    """按表计编号分组并按抄表时间排序。"""
    grouped: dict[str, list[MeterReading]] = {}
    for reading in readings:
        grouped.setdefault(reading.meter_id, []).append(reading)
    for items in grouped.values():
        items.sort(key=lambda r: r.read_ts)
    return grouped
