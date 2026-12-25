"""三条入站 adapter 共用的字段映射与安全强转（Task 6 / 17 / 18 / 19 底座）。

conformance 的关键：文件投递 / 只读 SQL / 能源平台 HTTP 三条路对同一份样例必须产出
**逐字段相等** 的 :class:`~energy_detect.models.MeterReading`。为此把「取值 → 读数」
的字段级变换集中到本模块，三个 adapter 都调用 :func:`build_meter_reading`，从构造上
保证一致性，而不是各写各的解析。

变换口径与 Task 1 已验证的文件 adapter 完全一致：

* 单位归一：``kWh / m3 / t``（含 ``m³`` / ``吨`` 等字面量）→ ``energy_type`` + 规范单位；
* 数字安全强转：去千分位逗号（半角 / 全角）、全角数字容错、``待核 / 待补 / -`` 视为空；
* 日期解析：``datetime`` / ``date`` / 常见中文字面量，一律落到院内时区 ``CN_TZ``；
* 倍率缺失按 ``1.0`` 并在该条读数上标 ``metric_unset``；倍率非正数 → 拒行；
* 汇总行（合计 / 小计 / 总计）与空值 / 脏行进 ``rejected_rows``，带 ``source_row``。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from ..models import (
    CN_TZ,
    ENERGY_UNITS,
    STATUS_MAP,
    UNIT_TO_ENERGY_TYPE,
    MeterReading,
)
from .base import RejectedRow

#: 抄表表里表示汇总而非明细的表计编号
SUMMARY_METER_IDS = {"合计", "小计", "总计", "合 计"}

#: 全角数字 / 标点 → 半角（用于 VARCHAR 安全强转）
_FULLWIDTH_TABLE = str.maketrans(
    "０１２３４５６７８９．，－＋",
    "0123456789.,-+",
)

#: 视为「空」的占位字面量
_EMPTY_TOKENS = {"", "-", "—", "/", "待核", "待补", "null", "none"}


def coerce_number(value: Any) -> float | None:
    """数字安全强转：允许千分位逗号（半角 / 全角）与全角数字；解析不出返回 ``None``。

    ``cum_value`` / ``period_value`` 以 VARCHAR 入库时走这里；非法值由调用方放进
    ``rejected_rows``（带 ``source_row``），**绝不静默置 0**。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().translate(_FULLWIDTH_TABLE)
    text = text.replace(",", "").replace("，", "").replace(" ", "").replace("\u3000", "")
    if text.lower() in _EMPTY_TOKENS:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_read_ts(value: Any) -> datetime | None:
    """日期解析：支持 ``datetime`` / ``date`` / 常见中文日期字面量，统一到 ``CN_TZ``。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=CN_TZ) if value.tzinfo is None else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=CN_TZ)
    text = str(value).strip()
    if not text:
        return None
    # ISO8601（含带时区偏移）优先
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.replace(tzinfo=CN_TZ) if parsed.tzinfo is None else parsed
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=CN_TZ)
        except ValueError:
            continue
    return None


def normalize_energy_unit(unit_raw: Any) -> tuple[str, str] | None:
    """单位字面量 → ``(energy_type, 规范单位)``；无法识别返回 ``None``。"""
    text = str(unit_raw or "").strip()
    if not text:
        return None
    energy_type = UNIT_TO_ENERGY_TYPE.get(text.lower())
    if energy_type is None:
        energy_type = UNIT_TO_ENERGY_TYPE.get(text)
    if energy_type is None:
        return None
    return energy_type, ENERGY_UNITS[energy_type]


def map_status(status_raw: Any) -> str:
    """表计状态字面量 → 内部状态枚举；未知按 ``normal``（与文件 adapter 口径一致）。"""
    return STATUS_MAP.get(str(status_raw or "").strip(), "normal")


def build_meter_reading(
    *,
    meter_id: Any,
    building_code: Any,
    dept_code: Any,
    unit_raw: Any,
    cum_raw: Any,
    period_raw: Any,
    read_ts_raw: Any,
    multiplier_raw: Any,
    status_raw: Any,
    meter_model: Any,
    source_row: int,
    raw_text: str,
    energy_type_raw: Any = None,
) -> tuple[MeterReading | None, RejectedRow | None]:
    """把一条原始记录转成 ``MeterReading``，失败时给出可点回的被拒行。

    三个 adapter 共用本函数，保证同一样例走三条路得到逐字段相等的结构。
    ``energy_type_raw`` 为可选的显式计量类型（SQL / HTTP 视图可能直接给出）；
    缺省时由 ``unit_raw`` 归一得出。
    """

    def _clean(value: Any) -> str:
        return str(value if value is not None else "").strip()

    meter_id_s = _clean(meter_id)
    if not meter_id_s:
        return None, RejectedRow(source_row, "表计编号为空", raw_text)
    if meter_id_s in SUMMARY_METER_IDS:
        return None, RejectedRow(source_row, "汇总行，非明细读数", raw_text)

    normalized = normalize_energy_unit(unit_raw)
    if normalized is None:
        return None, RejectedRow(source_row, f"单位无法识别：{_clean(unit_raw)!r}", raw_text)
    energy_type, canonical_unit = normalized
    # 显式给出的 energy_type 若与单位归一结果冲突，以单位归一为准（单位是计量口径的锚）
    if energy_type_raw is not None and _clean(energy_type_raw):
        given = _clean(energy_type_raw).lower()
        if given in ENERGY_UNITS and given != energy_type:
            return None, RejectedRow(
                source_row,
                f"计量类型与单位不匹配：给出 {given!r}，单位 {_clean(unit_raw)!r} 归一为 {energy_type!r}",
                raw_text,
            )

    cum_value = coerce_number(cum_raw)
    period_value = coerce_number(period_raw)
    if cum_value is None and period_value is None:
        return None, RejectedRow(source_row, "表底读数与本期用量均为空", raw_text)
    if cum_value is None:
        return None, RejectedRow(source_row, f"表底读数无法解析：{cum_raw!r}", raw_text)
    if period_value is None:
        return None, RejectedRow(source_row, f"本期用量无法解析：{period_raw!r}", raw_text)

    read_ts = parse_read_ts(read_ts_raw)
    if read_ts is None:
        return None, RejectedRow(source_row, f"抄表日期无法解析：{read_ts_raw!r}", raw_text)

    multiplier = coerce_number(multiplier_raw)
    flags: list[str] = []
    if multiplier is None:
        multiplier = 1.0
        flags.append("metric_unset")
    elif multiplier <= 0:
        return None, RejectedRow(source_row, f"倍率非正数：{multiplier}", raw_text)

    try:
        reading = MeterReading(
            meter_id=meter_id_s,
            building_code=_clean(building_code),
            dept_code=_clean(dept_code),
            energy_type=energy_type,
            unit=canonical_unit,
            read_ts=read_ts,
            cum_value=cum_value,
            period_value=period_value,
            multiplier=multiplier,
            meter_model=_clean(meter_model),
            status=map_status(status_raw),
            source_row=source_row,
            flags=tuple(flags),
        )
    except ValueError as exc:
        return None, RejectedRow(source_row, f"读数不合法：{exc}", raw_text)
    return reading, None


__all__ = [
    "SUMMARY_METER_IDS",
    "build_meter_reading",
    "coerce_number",
    "map_status",
    "normalize_energy_unit",
    "parse_read_ts",
]
