"""院内台账文件投递导入器（id 20）。

动力科以文件投递方式提供换表 / 作息 / 往次结论台账，与抄表读数同一条文件
通道（``ledger-inbox/`` 目录，xlsx 多 sheet 或按表分 csv）。本模块只做
「文件 → 台账 upsert + 审计」，不改 :mod:`energy_detect.ledger` 的任何表
结构与方法。

处置口径：

* **缺列显式报错**：必需列缺失时抛 :class:`MissingColumnError` 并点名缺了
  哪些列（不静默补默认值）；
* **编码探测**：csv 复用抄表 adapter 的 utf-8-sig → gb18030 探测，两者都
  失败显式报错，绝不静默按 latin-1 读；
* **日期格式混用**：``2026-10-01`` 与 ``2026/10/1`` 并存时统一解析为
  院内本地时区（CN_TZ）零时 ``datetime``；Excel 日期单元格与序列号也接受；
* **楼栋名归一**：前后空格 strip 后再作业务键（``building_code``）；
  ``window_start`` / ``window_end`` 归一为补零 ``HH:MM``，避免 ``9:00``
  与 ``09:00`` 被当成两个作息窗口；
* **重复行 upsert**：换表按 ``meter_id+change_date``、作息按
  ``building_code+day_type+window_start``、结论按
  ``meter_id+anomaly_type+window_start``（仓储方法在 ledger.py 已就位）；
  **每次 upsert 都写审计**（action ``ledger_insert`` / ``ledger_upsert``，
  detail 含 before / after / file / row），首次插入也留痕；
* **脏行处置**：单行业务键缺失或日期 / 倍率 / 时段解析失败 → 进
  ``rejected_rows``（带源行号与原因），不中断整份文件。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..ingest.file_adapter import EncodingError, detect_encoding
from ..ledger import Ledger
from ..models import CN_TZ, BuildingSchedule, MeterChange, PastConclusion

# --------------------------------------------------------------------------
# 错误语义
# --------------------------------------------------------------------------


class LedgerImportError(RuntimeError):
    """台账导入错误（带稳定错误码，供 observability 错误码表统一）。"""

    error_code = "LEDGER_IMPORT_ERROR"


class MissingColumnError(LedgerImportError):
    """台账文件缺少必需列：显式报错并点名缺哪些列。"""

    error_code = "LEDGER_MISSING_COLUMN"


# --------------------------------------------------------------------------
# 表规格：sheet 名 / 列别名 / 必需列
# --------------------------------------------------------------------------

#: 换表台账：sheet 名别名 → 内部表种
METER_CHANGE_SHEETS = ("换表记录", "换表台账", "meter_change")
SCHEDULE_SHEETS = ("楼栋作息", "作息台账", "building_schedule")
CONCLUSION_SHEETS = ("往次结论", "核查结论", "past_conclusion")

#: 列名别名（全部小写比较；内部字段名 → 可接受表头字面量）
METER_CHANGE_COLUMNS: dict[str, tuple[str, ...]] = {
    "meter_id": ("meter_id", "表计编号", "表号"),
    "old_meter_no": ("old_meter_no", "旧表号", "原表号"),
    "new_meter_no": ("new_meter_no", "新表号"),
    "change_date": ("change_date", "换表日期", "变更日期"),
    "multiplier_before": ("multiplier_before", "换表前倍率", "原倍率", "倍率(前)"),
    "multiplier_after": ("multiplier_after", "换表后倍率", "新倍率", "倍率(后)"),
    "reason": ("reason", "原因", "换表原因"),
}
METER_CHANGE_REQUIRED = ("meter_id", "change_date", "multiplier_before", "multiplier_after")

SCHEDULE_COLUMNS: dict[str, tuple[str, ...]] = {
    "building_code": ("building_code", "楼栋编码", "楼栋", "楼栋名称"),
    "day_type": ("day_type", "日类型", "日期类型"),
    "window_start": ("window_start", "窗口开始", "开始时间"),
    "window_end": ("window_end", "窗口结束", "结束时间"),
    "label": ("label", "标签", "备注"),
}
SCHEDULE_REQUIRED = ("building_code", "day_type", "window_start", "window_end")

CONCLUSION_COLUMNS: dict[str, tuple[str, ...]] = {
    "meter_id": ("meter_id", "表计编号", "表号"),
    "anomaly_type": ("anomaly_type", "异常类型"),
    "window_start": ("window_start", "窗口开始"),
    "conclusion": ("conclusion", "结论", "核查结论"),
    "checked_by": ("checked_by", "核查人"),
    "checked_at": ("checked_at", "核查时间", "核查日期"),
    "work_order_no": ("work_order_no", "工单号", "回执号"),
}
CONCLUSION_REQUIRED = (
    "meter_id", "anomaly_type", "window_start", "conclusion", "checked_by", "checked_at",
)

#: 日类型字面量归一（中英文并存）
DAY_TYPE_ALIASES: dict[str, str] = {
    "workday": "workday", "工作日": "workday", "weekday": "workday",
    "weekend": "weekend", "周末": "weekend",
    "holiday": "holiday", "节假日": "holiday", "节日": "holiday",
}

#: 表头搜索范围（前若干行内找字段名行）
HEADER_SEARCH_ROWS = 6

#: Excel 序列号纪元（1900 日期系统，含闰年 bug 偏移修正）
_EXCEL_EPOCH = datetime(1899, 12, 30, tzinfo=CN_TZ)

#: 日期字面量格式（混用格式在此归一）
_DATE_FORMATS = (
    "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日",
    "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M",
)


# --------------------------------------------------------------------------
# 结果结构
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RejectedLedgerRow:
    """被拒台账行：带源行号与拒绝原因，可点回原表核对。"""

    source_row: int
    reason: str
    raw: str


@dataclass(frozen=True)
class _TableCounts:
    inserted: int = 0
    updated: int = 0


@dataclass(frozen=True)
class LedgerImportReport:
    """一次台账导入的结果摘要（计数 + 被拒行 + 跳过 sheet）。"""

    source_file: str
    meter_changes: _TableCounts = field(default_factory=_TableCounts)
    schedules: _TableCounts = field(default_factory=_TableCounts)
    conclusions: _TableCounts = field(default_factory=_TableCounts)
    rejected_rows: tuple[RejectedLedgerRow, ...] = ()
    skipped_sheets: tuple[str, ...] = ()


# --------------------------------------------------------------------------
# 值解析
# --------------------------------------------------------------------------


def _cell(row: Sequence[Any], mapping: dict[str, int], name: str) -> Any:
    idx = mapping.get(name)
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _parse_float(value: Any) -> float | None:
    """倍率解析：允许千分位与空白，解析不出返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("，", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _parse_date(value: Any) -> datetime | None:
    """日期解析：datetime / date / Excel 序列号 / YYYYMMDD 整数 / 混用字面量。

    ``2026-10-01`` 与 ``2026/10/1`` 并存时统一归一为 CN_TZ 零时 datetime；
    解析不出返回 None（由调用方决定拒行还是报错）。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=CN_TZ) if value.tzinfo is None else value.astimezone(CN_TZ)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=CN_TZ)
    if isinstance(value, (int, float)):
        number = float(value)
        if 0 < number <= 100000:  # Excel 日期序列号
            return _EXCEL_EPOCH + timedelta(days=number)
        if 19000101 <= number <= 29991231:  # YYYYMMDD 整数
            try:
                return datetime.strptime(str(int(number)), "%Y%m%d").replace(tzinfo=CN_TZ)
            except ValueError:
                return None
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CN_TZ)
        except ValueError:
            continue
    return None


def _parse_hhmm(value: Any) -> str | None:
    """时段窗解析：归一为补零 ``HH:MM`` 字面量。

    接受 ``time`` / ``datetime`` 对象、``HH:MM`` / ``H:MM`` / ``HH:MM:SS``
    字面量、Excel 时间小数（0–1）。归一是为了业务键稳定：``9:00`` 与
    ``09:00`` 必须是同一个窗口。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, datetime):
        return value.strftime("%H:%M")
    if isinstance(value, (int, float)):
        number = float(value)
        if 0 <= number < 1:  # Excel 时间小数
            minutes = int(round(number * 1440)) % 1440
            return f"{minutes // 60:02d}:{minutes % 60:02d}"
        return None
    text = str(value).strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) in (2, 3) and all(p.isdigit() for p in parts[:2]):
        hour, minute = int(parts[0]), int(parts[1])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
    return None


def _is_blank_row(row: Sequence[Any]) -> bool:
    return all(v is None or str(v).strip() == "" for v in row)


def _raw_text(row: Sequence[Any]) -> str:
    return " | ".join(str(v) for v in row if v is not None and str(v).strip() != "")


# --------------------------------------------------------------------------
# 表头定位与列映射
# --------------------------------------------------------------------------


def _build_mapping(header: Sequence[Any], columns: dict[str, tuple[str, ...]]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, raw in enumerate(header):
        if raw is None:
            continue
        name = str(raw).strip().lower()
        for field_name, literals in columns.items():
            if field_name not in mapping and name in literals:
                mapping[field_name] = idx
    return mapping


def _locate_header(
    rows: Sequence[Sequence[Any]],
    columns: dict[str, tuple[str, ...]],
    required: Sequence[str],
    table_label: str,
) -> tuple[int, dict[str, int]]:
    """在前若干行内定位字段名行；必需列不全则抛 :class:`MissingColumnError`。

    返回 (1 起表头行号, 内部字段名 → 列号)。
    """
    best_mapping: dict[str, int] = {}
    best_hits = -1
    limit = min(HEADER_SEARCH_ROWS, len(rows))
    for r in range(limit):
        mapping = _build_mapping(rows[r], columns)
        if all(name in mapping for name in required):
            return r + 1, mapping
        if len(mapping) > best_hits:
            best_hits, best_mapping = len(mapping), mapping
    missing = [name for name in required if name not in best_mapping]
    recognized = "、".join(sorted(best_mapping)) or "（无）"
    raise MissingColumnError(
        f"台账文件「{table_label}」缺少必需列：{'、'.join(missing)}"
        f"（已识别列：{recognized}；必需列：{'、'.join(required)}）"
    )


# --------------------------------------------------------------------------
# 行 → 模型（解析失败进被拒行，不抛）
# --------------------------------------------------------------------------


def _change_from_row(
    row: Sequence[Any], mapping: dict[str, int], source_row: int, file_name: str
) -> tuple[MeterChange | None, RejectedLedgerRow | None]:
    meter_id = _text(_cell(row, mapping, "meter_id"))
    if not meter_id:
        return None, RejectedLedgerRow(source_row, "表计编号为空", _raw_text(row))
    change_date = _parse_date(_cell(row, mapping, "change_date"))
    if change_date is None:
        return None, RejectedLedgerRow(
            source_row, f"换表日期无法解析：{_cell(row, mapping, 'change_date')!r}", _raw_text(row)
        )
    before = _parse_float(_cell(row, mapping, "multiplier_before"))
    after = _parse_float(_cell(row, mapping, "multiplier_after"))
    if before is None or before <= 0:
        return None, RejectedLedgerRow(
            source_row, f"换表前倍率非法：{_cell(row, mapping, 'multiplier_before')!r}", _raw_text(row)
        )
    if after is None or after <= 0:
        return None, RejectedLedgerRow(
            source_row, f"换表后倍率非法：{_cell(row, mapping, 'multiplier_after')!r}", _raw_text(row)
        )
    change = MeterChange(
        meter_id=meter_id,
        old_meter_no=_text(_cell(row, mapping, "old_meter_no")),
        new_meter_no=_text(_cell(row, mapping, "new_meter_no")),
        change_date=change_date,
        multiplier_before=before,
        multiplier_after=after,
        reason=_text(_cell(row, mapping, "reason")),
        source_file=file_name,
        source_row=source_row,
    )
    return change, None


def _schedule_from_row(
    row: Sequence[Any], mapping: dict[str, int], source_row: int, file_name: str
) -> tuple[BuildingSchedule | None, RejectedLedgerRow | None]:
    building_code = _text(_cell(row, mapping, "building_code"))
    if not building_code:
        return None, RejectedLedgerRow(source_row, "楼栋编码为空", _raw_text(row))
    day_raw = _text(_cell(row, mapping, "day_type")).lower()
    day_type = DAY_TYPE_ALIASES.get(day_raw)
    if day_type is None:
        return None, RejectedLedgerRow(
            source_row, f"日类型无法识别：{_cell(row, mapping, 'day_type')!r}", _raw_text(row)
        )
    window_start = _parse_hhmm(_cell(row, mapping, "window_start"))
    window_end = _parse_hhmm(_cell(row, mapping, "window_end"))
    if window_start is None or window_end is None:
        return None, RejectedLedgerRow(
            source_row,
            f"时段窗必须为 HH:MM：开始={_cell(row, mapping, 'window_start')!r} "
            f"结束={_cell(row, mapping, 'window_end')!r}",
            _raw_text(row),
        )
    schedule = BuildingSchedule(
        building_code=building_code,
        day_type=day_type,
        window_start=window_start,
        window_end=window_end,
        label=_text(_cell(row, mapping, "label")),
        source_file=file_name,
        source_row=source_row,
    )
    return schedule, None


def _conclusion_from_row(
    row: Sequence[Any], mapping: dict[str, int], source_row: int
) -> tuple[PastConclusion | None, RejectedLedgerRow | None]:
    meter_id = _text(_cell(row, mapping, "meter_id"))
    anomaly_type = _text(_cell(row, mapping, "anomaly_type"))
    if not meter_id or not anomaly_type:
        return None, RejectedLedgerRow(source_row, "表计编号或异常类型为空", _raw_text(row))
    window_raw = _cell(row, mapping, "window_start")
    window_parsed = _parse_date(window_raw)
    if isinstance(window_raw, (datetime, date)):
        window_start = (
            window_raw.date().isoformat()
            if isinstance(window_raw, datetime)
            else window_raw.isoformat()
        )
    elif window_parsed is not None:
        window_start = window_parsed.date().isoformat()
    else:
        window_start = _text(window_raw)
    if not window_start:
        return None, RejectedLedgerRow(source_row, "窗口开始为空", _raw_text(row))
    conclusion = _text(_cell(row, mapping, "conclusion"))
    checked_by = _text(_cell(row, mapping, "checked_by"))
    if not conclusion or not checked_by:
        return None, RejectedLedgerRow(source_row, "核查结论或核查人为空", _raw_text(row))
    checked_at = _parse_date(_cell(row, mapping, "checked_at"))
    if checked_at is None:
        return None, RejectedLedgerRow(
            source_row, f"核查时间无法解析：{_cell(row, mapping, 'checked_at')!r}", _raw_text(row)
        )
    item = PastConclusion(
        meter_id=meter_id,
        anomaly_type=anomaly_type,
        window_start=window_start,
        conclusion=conclusion,
        checked_by=checked_by,
        checked_at=checked_at,
        work_order_no=_text(_cell(row, mapping, "work_order_no")),
    )
    return item, None


# --------------------------------------------------------------------------
# 解析阶段（只读文件，不写台账；缺列在此显式报错）
# --------------------------------------------------------------------------

#: 表种 → (内部标签, 列别名, 必需列, sheet 名别名)
_TABLE_SPECS: dict[str, tuple[str, dict[str, tuple[str, ...]], Sequence[str], Sequence[str]]] = {
    "meter_change": ("换表记录", METER_CHANGE_COLUMNS, METER_CHANGE_REQUIRED, METER_CHANGE_SHEETS),
    "building_schedule": ("楼栋作息", SCHEDULE_COLUMNS, SCHEDULE_REQUIRED, SCHEDULE_SHEETS),
    "past_conclusion": ("往次结论", CONCLUSION_COLUMNS, CONCLUSION_REQUIRED, CONCLUSION_SHEETS),
}


def _sheet_kind(title: str) -> str | None:
    lowered = title.strip().lower()
    for kind, (_, _, _, sheets) in _TABLE_SPECS.items():
        if lowered in {s.lower() for s in sheets}:
            return kind
    return None


def _parse_table(
    rows: Sequence[Sequence[Any]], kind: str, file_name: str
) -> tuple[list[tuple[Any, int]], list[RejectedLedgerRow]]:
    """把一个 sheet / 一份 csv 解析为 (模型+源行号) 列表与被拒行。"""
    label, columns, required, _ = _TABLE_SPECS[kind]
    header_row, mapping = _locate_header(rows, columns, required, label)
    builder = {
        "meter_change": lambda row, sr: _change_from_row(row, mapping, sr, file_name),
        "building_schedule": lambda row, sr: _schedule_from_row(row, mapping, sr, file_name),
        "past_conclusion": lambda row, sr: _conclusion_from_row(row, mapping, sr),
    }[kind]
    items: list[tuple[Any, int]] = []
    rejected: list[RejectedLedgerRow] = []
    for offset in range(header_row, len(rows)):  # 表头行号 1 起 → 数据从下一行
        row = rows[offset]
        if _is_blank_row(row):
            continue
        item, rej = builder(row, offset + 1)
        if item is not None:
            items.append((item, offset + 1))
        if rej is not None:
            rejected.append(rej)
    return items, rejected


# --------------------------------------------------------------------------
# 写入阶段（业务键 upsert + 每次留审计）
# --------------------------------------------------------------------------


def _row_to_dict(row: Any) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _before_meter_change(ledger: Ledger, meter_id: str, change_date: datetime) -> dict | None:
    conn = ledger.connect()
    row = conn.execute(
        "SELECT * FROM meter_change WHERE meter_id=? AND change_date=?",
        (meter_id, change_date.isoformat()),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def _before_schedule(ledger: Ledger, building_code: str, day_type: str, window_start: str) -> dict | None:
    conn = ledger.connect()
    row = conn.execute(
        "SELECT * FROM building_schedule WHERE building_code=? AND day_type=? AND window_start=?",
        (building_code, day_type, window_start),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def _before_conclusion(ledger: Ledger, meter_id: str, anomaly_type: str, window_start: str) -> dict | None:
    conn = ledger.connect()
    row = conn.execute(
        "SELECT * FROM past_conclusion WHERE meter_id=? AND anomaly_type=? AND window_start=?",
        (meter_id, anomaly_type, window_start),
    ).fetchone()
    return _row_to_dict(row) if row is not None else None


def _audit_upsert(
    ledger: Ledger,
    *,
    table: str,
    is_new: bool,
    before: dict | None,
    after: dict[str, Any],
    file_name: str,
    source_row: int,
    meter_id: str = "",
) -> None:
    """每次 upsert 写审计：旧值 / 新值 / 来源文件 / 行号（首次插入也留痕）。"""
    ledger.add_audit(
        actor="system",
        action="ledger_insert" if is_new else "ledger_upsert",
        meter_id=meter_id,
        period="",
        detail={
            "table": table,
            "before": before,
            "after": after,
            "file": file_name,
            "row": source_row,
        },
    )


def _write_items(
    ledger: Ledger,
    kind: str,
    items: list[tuple[Any, int]],
    file_name: str,
    counter: dict[str, int],
) -> None:
    """业务键 upsert + 每次留审计；``counter`` 累计 inserted / updated。"""
    for item, source_row in items:
        if kind == "meter_change":
            before = _before_meter_change(ledger, item.meter_id, item.change_date)
            is_new = ledger.upsert_meter_change(item)
            _audit_upsert(
                ledger, table="meter_change", is_new=is_new, before=before,
                after=item.to_row(), file_name=file_name, source_row=source_row,
                meter_id=item.meter_id,
            )
        elif kind == "building_schedule":
            before = _before_schedule(
                ledger, item.building_code, item.day_type, item.window_start
            )
            is_new = ledger.upsert_building_schedule(item)
            _audit_upsert(
                ledger, table="building_schedule", is_new=is_new, before=before,
                after=item.to_row(), file_name=file_name, source_row=source_row,
            )
        else:  # past_conclusion
            before = _before_conclusion(
                ledger, item.meter_id, item.anomaly_type, item.window_start
            )
            is_new = ledger.upsert_past_conclusion(item)
            _audit_upsert(
                ledger, table="past_conclusion", is_new=is_new, before=before,
                after=item.to_row(), file_name=file_name, source_row=source_row,
                meter_id=item.meter_id,
            )
        counter["inserted" if is_new else "updated"] += 1


# --------------------------------------------------------------------------
# 文件入口
# --------------------------------------------------------------------------


def _import_xlsx(path: Path, ledger: Ledger) -> LedgerImportReport:
    from openpyxl import load_workbook

    wb = load_workbook(path, data_only=True, read_only=False)
    try:
        parsed: list[tuple[str, list[tuple[Any, int]], list[RejectedLedgerRow]]] = []
        skipped: list[str] = []
        for ws in wb.worksheets:
            kind = _sheet_kind(str(ws.title or ""))
            if kind is None:
                if any(v is not None and str(v).strip() != "" for row in ws.iter_rows() for v in (c.value for c in row)):
                    skipped.append(str(ws.title or ""))
                continue
            rows = [[c.value for c in row] for row in ws.iter_rows()]
            items, rejected = _parse_table(rows, kind, path.name)
            parsed.append((kind, items, rejected))
    finally:
        wb.close()

    if not parsed:
        expected = "、".join(
            f"「{label}」" for label, _, _, _ in _TABLE_SPECS.values()
        )
        raise LedgerImportError(
            f"台账文件中未找到任何已知 sheet（期望 {expected}，或对应 csv 分表文件）："
            f"{path.name}"
        )
    return _commit(parsed, path.name, ledger, tuple(skipped))


def _classify_csv(rows: Sequence[Sequence[Any]]) -> str | None:
    for kind, (_, columns, required, _) in _TABLE_SPECS.items():
        try:
            _locate_header(rows, columns, required, _TABLE_SPECS[kind][0])
            return kind
        except MissingColumnError:
            continue
    return None


def _import_csv(path: Path, ledger: Ledger) -> LedgerImportReport:
    encoding = detect_encoding(path.read_bytes())
    text = path.read_bytes().decode(encoding)
    rows = [list(r) for r in csv.reader(io.StringIO(text))]
    if not rows:
        raise LedgerImportError(f"台账 csv 为空：{path.name}")
    kind = _classify_csv(rows)
    if kind is None:
        raise LedgerImportError(
            f"无法识别台账 csv 表种（{path.name}）：表头与「换表记录 / 楼栋作息 / 往次结论」"
            "任一必需列组合都不匹配"
        )
    items, rejected = _parse_table(rows, kind, path.name)
    return _commit([(kind, items, rejected)], path.name, ledger, ())


def _commit(
    parsed: list[tuple[str, list[tuple[Any, int]], list[RejectedLedgerRow]]],
    file_name: str,
    ledger: Ledger,
    skipped: tuple[str, ...],
) -> LedgerImportReport:
    """解析全部通过后才写台账：缺列 / 编码 / sheet 错一律在写入前显式抛出。"""
    counters = {
        "meter_change": {"inserted": 0, "updated": 0},
        "building_schedule": {"inserted": 0, "updated": 0},
        "past_conclusion": {"inserted": 0, "updated": 0},
    }
    rejected_all: list[RejectedLedgerRow] = []
    for kind, items, rejected in parsed:
        rejected_all.extend(rejected)
        _write_items(ledger, kind, items, file_name, counters[kind])

    def _counts(kind: str) -> _TableCounts:
        return _TableCounts(counters[kind]["inserted"], counters[kind]["updated"])

    return LedgerImportReport(
        source_file=file_name,
        meter_changes=_counts("meter_change"),
        schedules=_counts("building_schedule"),
        conclusions=_counts("past_conclusion"),
        rejected_rows=tuple(rejected_all),
        skipped_sheets=skipped,
    )


def import_ledger_file(path: str | Path, ledger: Ledger) -> LedgerImportReport:
    """导入一份台账投递文件（xlsx 多 sheet 或按表分 csv）。

    重复行按业务键 upsert，每次 upsert（含首次插入）写审计。解析阶段的
    结构性错误（缺列 / 编码 / 未知 sheet）显式抛出且不写任何行；单行业务
    错误进 ``rejected_rows``。
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"台账文件不存在：{p}")
    suffix = p.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        return _import_xlsx(p, ledger)
    if suffix == ".csv":
        return _import_csv(p, ledger)
    raise LedgerImportError(f"不支持的台账文件类型：{suffix}（支持 .xlsx / .csv）")


# --------------------------------------------------------------------------
# 查询接口（业务语义包装；仓储方法在 ledger.py）
# --------------------------------------------------------------------------


def ordered_changes(ledger: Ledger, meter_id: str) -> list[MeterChange]:
    """按日期升序的换表点序列（id 7 基线分段依据；跨段不比对）。"""
    return ledger.query_meter_changes(meter_id)


def buckets(ledger: Ledger, building_code: str) -> dict[str, list[BuildingSchedule]]:
    """作息分桶：按 day_type 分组、组内按 window_start 升序（id 21 基线依据）。

    三个 day_type 键恒存在（无记录为空列表），调用方不必判 KeyError。
    """
    out: dict[str, list[BuildingSchedule]] = {t: [] for t in BuildingSchedule.DAY_TYPES}
    for schedule in ledger.query_schedules(building_code=building_code):
        out.setdefault(schedule.day_type, []).append(schedule)
    for items in out.values():
        items.sort(key=lambda s: (s.window_start, s.window_end))
    return out


def latest_conclusion(
    ledger: Ledger, meter_id: str, anomaly_type: str | None = None
) -> PastConclusion | None:
    """最近一次往次结论（id 38 回流带出；按 checked_at 最近优先）。"""
    return ledger.latest_conclusion(meter_id, anomaly_type=anomaly_type)


__all__ = [
    "LedgerImportError",
    "LedgerImportReport",
    "MissingColumnError",
    "RejectedLedgerRow",
    "buckets",
    "import_ledger_file",
    "latest_conclusion",
    "ordered_changes",
]
