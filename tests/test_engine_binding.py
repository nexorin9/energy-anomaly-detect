# -*- coding: utf-8 -*-
"""实体绑定与换表点分段测试（Task 7）。

覆盖 task 7 step 6 的六类：分段正确性、跨段不比对、一表多号拒绝、编号缺失
拒绝、倍率错配拒判、换表阶跃不判异常；另覆盖 normalize_code 全角/空格/
大小写归一、segment_by_changes 空 changes 时整串一段、entity_key 唯一键。
词表断言与 tests/gold/gold_cases.jsonl（task 5 落盘）命名一致。
"""
from __future__ import annotations

from datetime import datetime

import pytest

from energy_detect.engine.binding import (
    ABSTAIN_CALIBER_AMBIGUOUS,
    ABSTAIN_ENTITY_UNBOUND,
    FAULT_METER_CHANGE_STEP,
    REASON_MISSING_METER_ID,
    REASON_MULTI_METER_NO,
    BindingResult,
    bind_entity,
    check_multiplier_consistency,
    detect_change_step,
    entity_key,
    normalize_code,
    segment_by_changes,
)
from energy_detect.models import MeterChange, MeterReading

_UNIT_BY_ENERGY = {"electric": "kWh", "water": "m3", "steam": "t"}


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _reading(
    meter_id: str = "E-M-201",
    building: str = "门诊楼",
    dept: str = "KF-01",
    energy: str = "electric",
    read_ts: str = "2026-09-30T08:00:00+08:00",
    cum_value: float = 1000.0,
    period_value: float = 500.0,
    multiplier: float = 1.0,
    source_row: int = 1,
    status: str = "normal",
) -> MeterReading:
    return MeterReading(
        meter_id=meter_id,
        building_code=building,
        dept_code=dept,
        energy_type=energy,
        unit=_UNIT_BY_ENERGY[energy],
        read_ts=_ts(read_ts),
        cum_value=cum_value,
        period_value=period_value,
        multiplier=multiplier,
        source_row=source_row,
        status=status,
    )


def _blank_id_reading(source_row: int = 107) -> MeterReading:
    """meter_id 为空的读数。

    ``MeterReading`` 构造器拒空编号（models.py），但金标准的实体未绑定样本
    （GOLD-060/061：meter_id=""）会以台账脏行形态到达引擎层，这里绕过
    ``__post_init__`` 按真实形态构造。
    """
    reading = object.__new__(MeterReading)
    object.__setattr__(reading, "meter_id", "")
    object.__setattr__(reading, "building_code", "门诊楼")
    object.__setattr__(reading, "dept_code", "OP-05")
    object.__setattr__(reading, "energy_type", "electric")
    object.__setattr__(reading, "unit", "kWh")
    object.__setattr__(reading, "read_ts", _ts("2026-10-31T08:00:00+08:00"))
    object.__setattr__(reading, "cum_value", 64890.0)
    object.__setattr__(reading, "period_value", 3430.0)
    object.__setattr__(reading, "multiplier", 1.0)
    object.__setattr__(reading, "meter_model", "")
    object.__setattr__(reading, "status", "normal")
    object.__setattr__(reading, "source_row", source_row)
    object.__setattr__(reading, "flags", ())
    return reading


def _change(
    meter_id: str = "E-M-280",
    date: str = "2026-06-10T00:00:00+08:00",
) -> MeterChange:
    return MeterChange(
        meter_id=meter_id,
        old_meter_no=f"{meter_id}-OLD",
        new_meter_no=meter_id,
        change_date=_ts(date),
        multiplier_before=1.0,
        multiplier_after=1.0,
        reason="到期轮换",
    )


# ---------------------------------------------------------------- normalize_code


def test_normalize_code_strips_and_lowercases():
    assert normalize_code("  E-M-201 ") == "e-m-201"
    assert normalize_code("Ｅ－Ｍ－２０１") == "e-m-201"  # 全角 → 半角
    assert normalize_code("ＡＢＣ１２３") == "abc123"
    assert normalize_code("\u3000门诊楼\u3000") == "门诊楼"  # 全角空格
    # 只去首尾空格：内部空格与生僻字保留（MeterReading 原文不动）
    assert normalize_code("住院部 䶮楼") == "住院部 䶮楼"


def test_normalize_code_idempotent_and_none_safe():
    assert normalize_code(normalize_code(" Ｅ-ｍ-２０１ ")) == "e-m-201"
    assert normalize_code(None) == ""


def test_entity_key_uses_normalized_codes():
    r = _reading(
        meter_id=" E-M-201 ",
        building="门诊楼",
        dept="KF-01",
        read_ts="2026-09-30T08:00:00+08:00",
    )
    assert entity_key(r) == ("e-m-201", "门诊楼", "2026-09")


# ---------------------------------------------------------------- bind_entity


def test_bind_entity_normal_is_bound():
    readings = [
        _reading(read_ts="2026-08-31T08:00:00+08:00", period_value=4980.0, source_row=101),
        _reading(read_ts="2026-09-30T08:00:00+08:00", period_value=5010.0, source_row=102),
    ]
    result = bind_entity(readings)
    assert isinstance(result, BindingResult)
    assert result.bound is True
    assert result.reason == ""
    assert result.abstain_reason == ""
    assert "E-M-201" in result.detail


def test_bind_entity_missing_meter_id_rejected():
    """编号缺失 → 未绑定 reason=missing_meter_id，拒判枚举 entity_unbound。"""
    readings = [
        _reading(read_ts="2026-09-30T08:00:00+08:00", source_row=101),
        _blank_id_reading(source_row=107),
    ]
    result = bind_entity(readings)
    assert result.bound is False
    assert result.reason == REASON_MISSING_METER_ID == "missing_meter_id"
    assert result.abstain_reason == ABSTAIN_ENTITY_UNBOUND == "entity_unbound"
    assert "107" in result.detail  # 可点回脏行源行号


def test_bind_entity_multi_meter_no_rejected():
    """一表多号：同楼栋/科室/计量类型两个编号 → 拒绝，不猜不合并。"""
    readings = [
        _reading(
            meter_id="E-M-201",
            building="门诊楼",
            read_ts="2026-09-30T08:00:00+08:00",
            source_row=101,
        ),
        _reading(
            meter_id="E-M-201A",
            building=" 门诊楼 ",  # 归一码相同 → 同一分组
            read_ts="2026-10-31T08:00:00+08:00",
            source_row=102,
        ),
    ]
    result = bind_entity(readings)
    assert result.bound is False
    assert result.reason == REASON_MULTI_METER_NO == "multi_meter_no"
    assert result.abstain_reason == ABSTAIN_ENTITY_UNBOUND
    assert "E-M-201A" in result.detail


def test_bind_entity_case_and_space_variants_are_same_meter():
    """编号仅大小写/空格/全角差异 → 归一后同号，不算一表多号。"""
    readings = [
        _reading(
            meter_id="E-M-201",
            building="门诊楼",
            read_ts="2026-09-30T08:00:00+08:00",
            source_row=101,
        ),
        _reading(
            meter_id=" ｅ－ｍ－２０１ ",
            building="门诊楼",
            read_ts="2026-10-31T08:00:00+08:00",
            source_row=102,
        ),
    ]
    assert bind_entity(readings).bound is True


def test_bind_entity_different_departments_do_not_collide():
    """同楼不同科室 / 不同计量类型各自分组，组内编号唯一 → bound。"""
    readings = [
        _reading(meter_id="E-M-201", dept="KF-01", source_row=101),
        _reading(meter_id="E-M-301", dept="MZ-02", source_row=102),
        _reading(meter_id="W-201", dept="KF-01", energy="water", source_row=103),
    ]
    assert bind_entity(readings).bound is True


def test_bind_entity_empty_readings_raises():
    with pytest.raises(ValueError):
        bind_entity([])


# ---------------------------------------------------------------- segment_by_changes

_MONTH_END_STAMPS = [
    "2026-03-31T08:00:00+08:00",
    "2026-04-30T08:00:00+08:00",
    "2026-05-31T08:00:00+08:00",
    "2026-06-30T08:00:00+08:00",
    "2026-07-31T08:00:00+08:00",
    "2026-08-31T08:00:00+08:00",
    "2026-09-30T08:00:00+08:00",
]


def _series(
    meter_id: str = "E-M-280",
    stamps: list[str] | None = None,
    values: list[float] | None = None,
) -> list[MeterReading]:
    stamps = stamps if stamps is not None else _MONTH_END_STAMPS
    values = values if values is not None else [500.0] * len(stamps)
    return [
        _reading(
            meter_id=meter_id,
            read_ts=s,
            cum_value=1000.0 * (i + 1),
            period_value=v,
            source_row=101 + i,
        )
        for i, (s, v) in enumerate(zip(stamps, values))
    ]


def test_segment_by_changes_splits_at_change_date():
    """分段正确性：2026-06-10 换表 → 旧表 3 期 / 新表 4 期两段。"""
    readings = _series()
    segments = segment_by_changes(readings, [_change()])
    assert len(segments) == 2
    assert [[r.period for r in seg] for seg in segments] == [
        ["2026-03", "2026-04", "2026-05"],
        ["2026-06", "2026-07", "2026-08", "2026-09"],
    ]
    # 段内保持时间升序；两段并集与输入一致（不重不漏）
    assert segments[0][-1].read_ts < segments[1][0].read_ts
    flat = [r for seg in segments for r in seg]
    assert sorted(flat, key=lambda r: r.source_row) == sorted(
        readings, key=lambda r: r.source_row
    )


def test_segment_by_changes_without_changes_is_single_segment():
    """空 changes → 整串一段。"""
    readings = _series(stamps=_MONTH_END_STAMPS[:3])
    segments = segment_by_changes(readings, [])
    assert len(segments) == 1
    assert [r.period for r in segments[0]] == ["2026-03", "2026-04", "2026-05"]


def test_segment_by_changes_sorts_unordered_input():
    """输入乱序 → 按 read_ts 升序切段。"""
    readings = _series(stamps=_MONTH_END_STAMPS[:3])
    shuffled = [readings[2], readings[0], readings[1]]
    segments = segment_by_changes(shuffled, [])
    assert [r.source_row for r in segments[0]] == [101, 102, 103]


def test_segment_change_boundary_goes_to_new_segment():
    """落在 change_date（含）上的读数归新段：新表自换表日起算。"""
    readings = [
        _reading(meter_id="E-M-280", read_ts="2026-06-09T23:59:00+08:00", source_row=1),
        _reading(meter_id="E-M-280", read_ts="2026-06-10T00:00:00+08:00", source_row=2),
        _reading(meter_id="E-M-280", read_ts="2026-06-11T08:00:00+08:00", source_row=3),
    ]
    segments = segment_by_changes(
        readings, [_change(date="2026-06-10T00:00:00+08:00")]
    )
    assert [[r.source_row for r in seg] for seg in segments] == [[1], [2, 3]]


def test_segment_by_changes_multiple_points():
    """两个换表点 → 三段。"""
    readings = _series(
        stamps=[
            "2026-02-28T08:00:00+08:00",
            "2026-03-31T08:00:00+08:00",
            "2026-04-30T08:00:00+08:00",
            "2026-05-31T08:00:00+08:00",
            "2026-06-30T08:00:00+08:00",
        ]
    )
    segments = segment_by_changes(
        readings,
        [
            _change(date="2026-03-15T00:00:00+08:00"),
            _change(date="2026-05-15T00:00:00+08:00"),
        ],
    )
    assert [[r.period for r in seg] for seg in segments] == [
        ["2026-02"],
        ["2026-03", "2026-04"],
        ["2026-05", "2026-06"],
    ]


def test_segment_ignores_changes_of_other_meters():
    """其他表计的换表记录不切本组读数。"""
    readings = _series(meter_id="E-M-201", stamps=_MONTH_END_STAMPS[:3])
    segments = segment_by_changes(readings, [_change(meter_id="E-M-999")])
    assert len(segments) == 1
    assert len(segments[0]) == 3


def test_segment_change_before_all_readings_no_empty_head():
    """换表点早于全部读数 → 只产一段，不产出空段。"""
    readings = _series(stamps=_MONTH_END_STAMPS[-2:])
    segments = segment_by_changes(
        readings, [_change(date="2026-01-01T00:00:00+08:00")]
    )
    assert len(segments) == 1
    assert len(segments[0]) == 2


def test_segment_empty_readings_returns_empty_list():
    assert segment_by_changes([], []) == []
    assert segment_by_changes([], [_change()]) == []


# ---------------------------------------------------------------- detect_change_step


def _step_series(values: list[float]) -> tuple[list[MeterReading], MeterReading]:
    """GOLD-045/046 形态：7 期历史 + 1 期本期（月末抄表）。"""
    stamps = _MONTH_END_STAMPS + ["2026-10-31T08:00:00+08:00"]
    readings = _series(meter_id="E-M-280", stamps=stamps, values=values)
    return readings[:-1], readings[-1]


def test_detect_change_step_true_on_upward_jump():
    """GOLD-045：6 月换表，换表前 ~4000 / 后 ~8000 → 比值 2.03 > 2 → True。"""
    history, current = _step_series(
        [4000.0, 4100.0, 3950.0, 8000.0, 8200.0, 7900.0, 8100.0, 8000.0]
    )
    changes = [_change(meter_id="E-M-280", date="2026-06-10T00:00:00+08:00")]
    assert detect_change_step(history, current, changes) is True
    assert FAULT_METER_CHANGE_STEP == "meter_change_step"  # 金标准坏表词表


def test_detect_change_step_true_on_downward_jump():
    """GOLD-046：7 月换表，前 ~1500 / 后 ~600 → 双向比值 2.52 > 2 → True。"""
    history, current = _step_series(
        [1500.0, 1520.0, 1480.0, 1510.0, 600.0, 620.0, 590.0, 600.0]
    )
    changes = [_change(meter_id="E-M-280", date="2026-07-01T00:00:00+08:00")]
    assert detect_change_step(history, current, changes) is True


def test_detect_change_step_false_without_change_record():
    """无换表记录（或记录属于其他表）→ 不判换表事件，返回 False。"""
    history, current = _step_series(
        [4000.0, 4100.0, 3950.0, 8000.0, 8200.0, 7900.0, 8100.0, 8000.0]
    )
    assert detect_change_step(history, current, []) is False
    assert detect_change_step(history, current, [_change(meter_id="E-M-999")]) is False


def test_detect_change_step_false_without_ratio_jump():
    """有换表记录但换表前后用量平稳（比值 ≈ 1.02）→ 非突变。"""
    history, current = _step_series(
        [5000.0, 5100.0, 4950.0, 5050.0, 5000.0, 5100.0, 4950.0, 5000.0]
    )
    changes = [_change(meter_id="E-M-280", date="2026-06-10T00:00:00+08:00")]
    assert detect_change_step(history, current, changes) is False


def test_detect_change_step_false_when_change_after_current():
    """换表发生在本期之后 → 不覆盖本期，返回 False。"""
    history, current = _step_series(
        [4000.0, 4100.0, 3950.0, 8000.0, 8200.0, 7900.0, 8100.0, 8000.0]
    )
    changes = [_change(meter_id="E-M-280", date="2026-11-10T00:00:00+08:00")]
    assert detect_change_step(history, current, changes) is False


def test_detect_change_step_respects_step_ratio():
    """阈值可调：GOLD-045 比值 ≈ 2.025 → step_ratio=2.0 True / 3.0 False。"""
    history, current = _step_series(
        [4000.0, 4100.0, 3950.0, 8000.0, 8200.0, 7900.0, 8100.0, 8000.0]
    )
    changes = [_change(meter_id="E-M-280", date="2026-06-10T00:00:00+08:00")]
    assert detect_change_step(history, current, changes, step_ratio=2.0) is True
    assert detect_change_step(history, current, changes, step_ratio=3.0) is False


# ---------------------------------------------------------------- check_multiplier_consistency


def test_multiplier_first_period_cannot_be_checked():
    """prev=None（段内首期）→ True：无法校验，不算错配。"""
    current = _reading(cum_value=1000.0, period_value=500.0)
    assert check_multiplier_consistency(None, current) is True


def test_multiplier_consistent():
    """cum 差分 × 倍率 == period_value → 自洽。"""
    prev = _reading(cum_value=1000.0, period_value=500.0)
    current = _reading(cum_value=1500.0, period_value=500.0)
    assert check_multiplier_consistency(prev, current) is True


def test_multiplier_applied_to_difference():
    """倍率 10：(150-100)×10 == 500 → 自洽。"""
    prev = _reading(cum_value=100.0, period_value=500.0, multiplier=10.0)
    current = _reading(cum_value=150.0, period_value=500.0, multiplier=10.0)
    assert check_multiplier_consistency(prev, current) is True


def test_multiplier_mismatch_is_rejected():
    """倍率错配 → False；判定层按口径不明（caliber_ambiguous，R2）拒判。"""
    prev = _reading(cum_value=1000.0, period_value=500.0)
    current = _reading(cum_value=1500.0, period_value=5000.0)  # 应为 500
    assert check_multiplier_consistency(prev, current) is False
    assert ABSTAIN_CALIBER_AMBIGUOUS == "caliber_ambiguous"  # 金标准词表


def test_multiplier_relative_tolerance():
    """相对容差 1e-6：浮点加法噪声不判错配。"""
    prev = _reading(cum_value=0.0, period_value=0.0)
    current = _reading(cum_value=0.3, period_value=0.1 + 0.2)
    assert check_multiplier_consistency(prev, current) is True


def test_multiplier_stopped_meter_zero_difference():
    """计划停用（GOLD-028 形态）：cum 不变且 period_value=0 → 自洽。"""
    prev = _reading(cum_value=60710.0, period_value=3260.0)
    current = _reading(
        cum_value=60710.0, period_value=0.0, source_row=107, status="stopped"
    )
    assert check_multiplier_consistency(prev, current) is True
