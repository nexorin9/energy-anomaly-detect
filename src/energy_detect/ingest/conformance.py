"""三条入站 adapter 一致性 conformance（Task 19）。

取数层是否成立靠这一条验收：同一份脱敏抄表样例分别经**文件投递 / 只读 SQL /
能源平台 HTTP** 三条路进来，必须产出**逐字段相等**的 :class:`~energy_detect.models.MeterReading`，
且差异要能逐字段指出（字段名 + 两侧取值 + 差异原因）。差异非空即判不一致。

这是本轮「取数形态 ≥3 种真实形态」的机检落点，也是 id 17 / id 18 的验收出口。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from ..models import MeterReading

#: 逐字段对比的字段全集（MeterReading 的所有字段，含 source_row / flags / 倍率）
COMPARE_FIELDS: tuple[str, ...] = (
    "meter_id",
    "building_code",
    "dept_code",
    "energy_type",
    "unit",
    "read_ts",
    "cum_value",
    "period_value",
    "multiplier",
    "meter_model",
    "status",
    "source_row",
    "flags",
)


@dataclass(frozen=True)
class FieldDiff:
    """一处字段差异：字段名 + 两侧取值 + 差异原因。"""

    field: str
    left: Any
    right: Any
    reason: str


def diff_readings(a: MeterReading, b: MeterReading) -> list[FieldDiff]:
    """对比两条读数，逐字段返回差异；空列表即完全一致。"""
    diffs: list[FieldDiff] = []
    for name in COMPARE_FIELDS:
        va = getattr(a, name, None)
        vb = getattr(b, name, None)
        if va != vb:
            diffs.append(
                FieldDiff(
                    field=name,
                    left=va,
                    right=vb,
                    reason=f"字段 {name} 不一致：左（{getattr(a, 'meter_id', '?')}#{getattr(a, 'source_row', '?')}）={va!r}，右（{getattr(b, 'meter_id', '?')}#{getattr(b, 'source_row', '?')}）={vb!r}",
                )
            )
    return diffs


def diff_reading_lists(left: Sequence[MeterReading], right: Sequence[MeterReading]) -> list[FieldDiff]:
    """按顺序对比两份读数列表；条数不等本身记一处差异。"""
    if len(left) != len(right):
        return [
            FieldDiff(
                field="<list-length>",
                left=len(left),
                right=len(right),
                reason=f"读数条数不一致：左 {len(left)} 条，右 {len(right)} 条",
            )
        ]
    diffs: list[FieldDiff] = []
    for i, (a, b) in enumerate(zip(left, right)):
        for d in diff_readings(a, b):
            diffs.append(
                FieldDiff(field=f"#{i}.{d.field}", left=d.left, right=d.right, reason=d.reason)
            )
    return diffs


def consistent(left: Sequence[MeterReading], right: Sequence[MeterReading]) -> bool:
    """两条读数列表是否逐字段一致（供断言与跑批门控复用）。"""
    return not diff_reading_lists(left, right)


__all__ = ["COMPARE_FIELDS", "FieldDiff", "consistent", "diff_readings", "diff_reading_lists"]
