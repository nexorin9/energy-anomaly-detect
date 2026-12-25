# -*- coding: utf-8 -*-
"""作息分桶基线测试（Task 21）+ compute_baseline 换表段参数（Task 7）。

覆盖 task 21 step 5 的四类：分桶正确性（workday_night / weekend_all 等桶
归属）、跨零点窗口切分、样本不足拒判（<6 期与桶内 <3 期两级）、节假日回退
标注 basis='fallback'；另覆盖 classify_day 三类、楼栋归一码匹配、同表计/
同期剔除、单样本 spread=0.0，以及 compute_baseline「跨段不比对」的段行为
与默认签名兼容。
"""
from __future__ import annotations

from datetime import date, datetime

import pytest

from energy_detect.engine.baseline import (
    BucketBaseline,
    classify_bucket,
    classify_day,
    compute_baseline,
    compute_bucket_baseline,
)
from energy_detect.engine.binding import segment_by_changes
from energy_detect.models import BuildingSchedule, MeterChange, MeterReading

_UNIT_BY_ENERGY = {"electric": "kWh", "water": "m3", "steam": "t"}


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _reading(
    meter_id: str = "E-M-201",
    building: str = "门诊楼",
    dept: str = "KF-01",
    energy: str = "electric",
    read_ts: str = "2026-09-30T08:00:00+08:00",
    cum_value: float = 0.0,
    period_value: float = 0.0,
    multiplier: float = 1.0,
    source_row: int = 0,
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
    )


def _schedule(
    building: str = "门诊楼",
    day_type: str = "workday",
    start: str = "08:00",
    end: str = "18:00",
    label: str = "",
) -> BuildingSchedule:
    return BuildingSchedule(
        building_code=building,
        day_type=day_type,
        window_start=start,
        window_end=end,
        label=label,
    )


def _workday_night_schedules() -> list[BuildingSchedule]:
    """GOLD-022 形态：工作日有日间窗 + 跨零点夜间窗。"""
    return [
        _schedule(day_type="workday", start="08:00", end="18:00", label="日间"),
        _schedule(day_type="workday", start="19:00", end="07:00", label="夜间"),
    ]


# 工作日（周三/五/一/三/五/二），每月一期；周末（均为周六），每月一期。
# 日期星期已按 2026 年日历核对（2026-09-15 周二、2026-09-12 周六等）。
_WORKDAY_DATES = [
    "2026-04-15",
    "2026-05-15",
    "2026-06-15",
    "2026-07-15",
    "2026-08-14",
    "2026-09-15",
]
_WEEKEND_DATES = [
    "2026-04-11",
    "2026-05-09",
    "2026-06-06",
    "2026-07-04",
    "2026-08-08",
    "2026-09-12",
]
# 6 期 5000±200：均值 5000，样本标准差 sqrt(48000) ≈ 219.089
_BUCKET_VALUES = [4800.0, 5200.0, 4800.0, 5200.0, 4800.0, 5200.0]

_MONTH_END_STAMPS = [
    "2026-03-31T08:00:00+08:00",
    "2026-04-30T08:00:00+08:00",
    "2026-05-31T08:00:00+08:00",
    "2026-06-30T08:00:00+08:00",
    "2026-07-31T08:00:00+08:00",
    "2026-08-31T08:00:00+08:00",
    "2026-09-30T08:00:00+08:00",
]


# ---------------------------------------------------------------- classify_day


def test_classify_day_three_kinds():
    assert classify_day(date(2026, 9, 15)) == "workday"  # 周二
    assert classify_day(date(2026, 9, 12)) == "weekend"  # 周六
    assert classify_day(date(2026, 9, 13)) == "weekend"  # 周日
    assert classify_day("2026-10-01") == "workday"  # 周四，未列节假日


def test_classify_day_holiday_precedence():
    """节假日表由调用方传入；holiday 优先于 weekend；不内置节假日表。"""
    holidays = frozenset({"2026-10-01", "2026-09-12"})
    assert classify_day(date(2026, 10, 1), holidays) == "holiday"  # 周四列节假日
    assert classify_day(date(2026, 9, 12), holidays) == "holiday"  # 周六优先判节假日
    assert classify_day(_ts("2026-10-01T22:00:00+08:00"), holidays) == "holiday"
    assert classify_day(date(2026, 10, 1)) == "workday"  # 缺省无节假日表


# ---------------------------------------------------------------- classify_bucket / 跨零点


def test_classify_bucket_workday_day_and_night():
    """分桶正确性：日间窗内 → workday_day；夜间窗内 → workday_night。"""
    schedules = _workday_night_schedules()
    # 10:00 在日间窗 08:00–18:00（非夜间窗）内 → day
    assert (
        classify_bucket(_ts("2026-09-15T10:00:00+08:00"), "门诊楼", schedules)
        == "workday_day"
    )
    # 22:00 在夜间窗 19:00–07:00 的前半段（当日 19:00–24:00）→ night
    assert (
        classify_bucket(_ts("2026-09-15T22:00:00+08:00"), "门诊楼", schedules)
        == "workday_night"
    )
    # 02:00 在跨零点窗的后半段（次日 00:00–07:00）→ night（跨零点切分生效）
    assert (
        classify_bucket(_ts("2026-09-15T02:00:00+08:00"), "门诊楼", schedules)
        == "workday_night"
    )


def test_classify_bucket_window_boundaries():
    """窗口边界：start 含、end 不含；日间窗外 → day。"""
    schedules = _workday_night_schedules()
    assert (
        classify_bucket(_ts("2026-09-15T19:00:00+08:00"), "门诊楼", schedules)
        == "workday_night"
    )  # 夜间窗起点含
    assert (
        classify_bucket(_ts("2026-09-15T07:00:00+08:00"), "门诊楼", schedules)
        == "workday_day"
    )  # 跨零点窗终点不含
    assert (
        classify_bucket(_ts("2026-09-15T18:00:00+08:00"), "门诊楼", schedules)
        == "workday_day"
    )  # 日间窗终点不含，且无夜间窗覆盖


def test_classify_bucket_weekend_without_rows_is_all():
    """weekend / holiday 无作息行 → 统一 all（夜间时刻也不变桶）。"""
    schedules = _workday_night_schedules()  # 只有工作日行
    assert (
        classify_bucket(_ts("2026-09-12T10:00:00+08:00"), "门诊楼", schedules)
        == "weekend_all"
    )
    assert (
        classify_bucket(_ts("2026-09-12T22:00:00+08:00"), "门诊楼", schedules)
        == "weekend_all"
    )
    holidays = frozenset({"2026-10-01"})
    assert (
        classify_bucket(
            _ts("2026-10-01T22:00:00+08:00"), "门诊楼", schedules, holidays
        )
        == "holiday_all"
    )


def test_classify_bucket_building_matched_by_normalized_code():
    """楼栋按归一码匹配：首尾空格不影响分桶；他楼无作息行 → all。"""
    schedules = [
        _schedule(building=" 门诊楼 ", start="19:00", end="07:00", label="夜间")
    ]
    assert (
        classify_bucket(_ts("2026-09-15T22:00:00+08:00"), "门诊楼", schedules)
        == "workday_night"
    )
    assert (
        classify_bucket(_ts("2026-09-15T22:00:00+08:00"), "住院楼", schedules)
        == "workday_all"
    )


# ---------------------------------------------------------------- compute_bucket_baseline


def test_compute_bucket_baseline_primary_night_bucket():
    """6 期历史 5000±200、本期 7500 → expected≈5000、usable、basis='primary'。

    同期另放 3 条日间桶读数（~3000）证明分桶隔离：本期夜间桶不混日间样本。
    """
    schedules = _workday_night_schedules()
    history = [
        _reading(
            read_ts=f"{d}T22:00:00+08:00", period_value=v, source_row=101 + i
        )
        for i, (d, v) in enumerate(zip(_WORKDAY_DATES, _BUCKET_VALUES))
    ]
    history += [
        _reading(
            read_ts=f"{d}T10:00:00+08:00", period_value=3000.0, source_row=201 + i
        )
        for i, d in enumerate(_WORKDAY_DATES[:3])
    ]
    current = _reading(
        read_ts="2026-10-15T22:00:00+08:00", period_value=7500.0, source_row=301
    )
    result = compute_bucket_baseline(history, current, schedules)
    assert isinstance(result, BucketBaseline)
    assert result.usable is True
    assert result.basis == "primary"
    assert result.bucket == "workday_night"
    assert result.expected == pytest.approx(5000.0, rel=1e-9)
    assert result.n_samples == 6
    assert result.spread == pytest.approx(219.089, rel=1e-3)  # 样本标准差
    assert result.reason == ""


def test_compute_bucket_baseline_weekend_all():
    """周末本期 → weekend_all 桶（无周末作息行；22:00 夜间时刻也不变桶）。"""
    schedules = _workday_night_schedules()  # 只有工作日行
    history = [
        _reading(
            read_ts=f"{d}T10:00:00+08:00", period_value=v, source_row=101 + i
        )
        for i, (d, v) in enumerate(zip(_WEEKEND_DATES, _BUCKET_VALUES))
    ]
    current = _reading(
        read_ts="2026-10-10T22:00:00+08:00", period_value=7500.0, source_row=201
    )  # 2026-10-10 周六
    result = compute_bucket_baseline(history, current, schedules)
    assert result.usable is True
    assert result.basis == "primary"
    assert result.bucket == "weekend_all"
    assert result.expected == pytest.approx(5000.0, rel=1e-9)
    assert result.n_samples == 6


def test_compute_bucket_baseline_history_gate_r7():
    """第一级拒判（R7）：有效历史 < 6 期 → usable=False、expected=None、
    不产出偏离倍数，reason 含「基线不足」与金标准词表。"""
    history = [
        _reading(
            read_ts=f"{d}T22:00:00+08:00", period_value=v, source_row=101 + i
        )
        for i, (d, v) in enumerate(zip(_WORKDAY_DATES[-4:], _BUCKET_VALUES[-4:]))
    ]  # 仅 4 期
    current = _reading(
        read_ts="2026-10-15T22:00:00+08:00", period_value=7500.0, source_row=201
    )
    result = compute_bucket_baseline(history, current, _workday_night_schedules())
    assert result.usable is False
    assert result.expected is None
    assert result.n_samples == 0
    assert result.basis == "primary"
    assert "基线不足" in result.reason
    assert "baseline_insufficient" in result.reason
    assert "不产出偏离倍数" in result.reason


def test_compute_bucket_baseline_history_gate_boundary():
    """5 期 < 6 → 拒判；6 期可建模（GOLD-047/048 形态）。"""
    five = [
        _reading(
            read_ts=f"{d}T22:00:00+08:00", period_value=5000.0, source_row=101 + i
        )
        for i, d in enumerate(_WORKDAY_DATES[:5])
    ]
    current = _reading(
        read_ts="2026-10-15T22:00:00+08:00", period_value=7500.0, source_row=201
    )
    result = compute_bucket_baseline(five, current, _workday_night_schedules())
    assert result.usable is False
    assert "5 期 < 6 期" in result.reason


def test_compute_bucket_baseline_bucket_gate():
    """第二级拒判：历史 ≥ 6 期但本期桶内样本 < 3 → usable=False；
    workday 不回退（holiday 桶才回退，workday 桶不足即拒判）。"""
    schedules = _workday_night_schedules()
    # 夜间桶 4 期（≥3 可用），日间桶仅 2 期（<3）；本期在日间桶
    night_dates = _WORKDAY_DATES[:4]
    day_dates = _WORKDAY_DATES[4:]
    history = [
        _reading(
            read_ts=f"{d}T22:00:00+08:00", period_value=v, source_row=101 + i
        )
        for i, (d, v) in enumerate(zip(night_dates, _BUCKET_VALUES[:4]))
    ]
    history += [
        _reading(
            read_ts=f"{d}T10:00:00+08:00", period_value=3000.0, source_row=201 + i
        )
        for i, d in enumerate(day_dates)
    ]
    current = _reading(
        read_ts="2026-10-15T10:00:00+08:00", period_value=7500.0, source_row=301
    )
    result = compute_bucket_baseline(history, current, schedules)
    assert result.usable is False
    assert result.expected is None
    assert result.bucket == "workday_day"
    assert result.n_samples == 2
    assert "基线不足" in result.reason
    assert "baseline_insufficient" in result.reason


def test_compute_bucket_baseline_holiday_fallback_all():
    """节假日回退：holiday 桶 < 3 → 回退同 daypart 的 workday 桶，
    basis='fallback'、reason 写明回退；期望值取工作日桶均值而非节假日样本。"""
    holidays = frozenset({"2026-09-10", "2026-10-01"})
    history = [
        _reading(
            read_ts=f"{d}T10:00:00+08:00", period_value=v, source_row=101 + i
        )
        for i, (d, v) in enumerate(zip(_WORKDAY_DATES, _BUCKET_VALUES))
    ]
    # 节假日样本仅 1 期（2026-09-10 列节假日）→ holiday_all 桶不足
    history.append(
        _reading(
            read_ts="2026-09-10T10:00:00+08:00", period_value=4300.0, source_row=150
        )
    )
    current = _reading(
        read_ts="2026-10-01T10:00:00+08:00", period_value=7500.0, source_row=201
    )
    result = compute_bucket_baseline(history, current, [], holidays)
    assert result.usable is True
    assert result.basis == "fallback"
    assert result.bucket == "workday_all"
    assert result.expected == pytest.approx(5000.0, rel=1e-9)  # 非 4300
    assert result.n_samples == 6
    assert "回退" in result.reason


def test_compute_bucket_baseline_holiday_fallback_same_daypart_first():
    """回退优先级：先同 daypart 的 workday 桶（workday_night），而非 all 桶。"""
    holidays = frozenset({"2026-09-10", "2026-10-01"})
    schedules = [
        _schedule(day_type="workday", start="19:00", end="07:00", label="夜间"),
        _schedule(day_type="holiday", start="20:00", end="06:00", label="节假日夜间"),
    ]
    history = [
        _reading(
            read_ts=f"{d}T22:00:00+08:00", period_value=v, source_row=101 + i
        )
        for i, (d, v) in enumerate(zip(_WORKDAY_DATES, _BUCKET_VALUES))
    ]
    # 2026-09-10 列节假日；23:00 在节假日夜间窗 20:00–06:00 → holiday_night 仅 1 期
    history.append(
        _reading(
            read_ts="2026-09-10T23:00:00+08:00", period_value=4300.0, source_row=150
        )
    )
    current = _reading(
        read_ts="2026-10-01T23:00:00+08:00", period_value=7500.0, source_row=201
    )
    result = compute_bucket_baseline(history, current, schedules, holidays)
    assert result.usable is True
    assert result.basis == "fallback"
    assert result.bucket == "workday_night"  # 同 daypart 回退优先
    assert result.expected == pytest.approx(5000.0, rel=1e-9)
    assert "workday_night" in result.reason


def test_compute_bucket_baseline_holiday_fallback_all_insufficient():
    """节假日桶与工作日回退桶均不足 → usable=False（不硬判）。"""
    holidays = frozenset({"2026-10-01"})
    # 6 期历史（4–9 月各一期）：workday 仅 2 期、weekend 4 期 → workday_all 桶 < 3
    history = [
        _reading(
            read_ts=f"{d}T10:00:00+08:00", period_value=5000.0, source_row=101 + i
        )
        for i, d in enumerate(_WORKDAY_DATES[:2])
    ]
    history += [
        _reading(
            read_ts=f"{d}T10:00:00+08:00", period_value=4000.0, source_row=201 + i
        )
        for i, d in enumerate(_WEEKEND_DATES[2:])  # 06-06 / 07-04 / 08-08 / 09-12
    ]
    current = _reading(
        read_ts="2026-10-01T10:00:00+08:00", period_value=7500.0, source_row=301
    )
    result = compute_bucket_baseline(history, current, [], holidays)
    assert result.usable is False
    assert result.expected is None
    assert result.bucket == "holiday_all"
    assert "基线不足" in result.reason
    assert "baseline_insufficient" in result.reason
    assert "工作日回退桶亦不足" in result.reason


def test_compute_bucket_baseline_single_sample_spread_zero():
    """spread = 桶内样本标准差；样本 < 2 时 0.0（min_bucket_samples=1 放行）。"""
    schedules = _workday_night_schedules()
    history = [
        _reading(
            read_ts=f"{d}T22:00:00+08:00", period_value=v, source_row=101 + i
        )
        for i, (d, v) in enumerate(zip(_WORKDAY_DATES[:5], _BUCKET_VALUES[:5]))
    ]
    history.append(
        _reading(
            read_ts="2026-09-15T10:00:00+08:00", period_value=3000.0, source_row=150
        )
    )  # 日间桶仅 1 期
    current = _reading(
        read_ts="2026-10-15T10:00:00+08:00", period_value=3100.0, source_row=201
    )
    result = compute_bucket_baseline(
        history, current, schedules, min_bucket_samples=1
    )
    assert result.usable is True
    assert result.bucket == "workday_day"
    assert result.expected == pytest.approx(3000.0)
    assert result.spread == 0.0
    assert result.n_samples == 1


def test_compute_bucket_baseline_filters_other_meters_and_current_period():
    """历史只取同表计编号（归一码），并剔除与本期同期间的行。"""
    schedules = _workday_night_schedules()
    history = [
        _reading(
            read_ts=f"{d}T22:00:00+08:00", period_value=v, source_row=101 + i
        )
        for i, (d, v) in enumerate(zip(_WORKDAY_DATES, _BUCKET_VALUES))
    ]
    history.append(
        _reading(
            meter_id="E-M-999",
            read_ts="2026-05-20T22:00:00+08:00",
            period_value=100.0,
            source_row=150,
        )
    )  # 其他表计读数 → 忽略
    history.append(
        _reading(
            read_ts="2026-10-14T22:00:00+08:00",
            period_value=99999.0,
            source_row=151,
        )
    )  # 与本期同期间 → 剔除
    current = _reading(
        read_ts="2026-10-15T22:00:00+08:00", period_value=7500.0, source_row=201
    )
    result = compute_bucket_baseline(history, current, schedules)
    assert result.usable is True
    assert result.n_samples == 6
    assert result.expected == pytest.approx(5000.0, rel=1e-9)


# ---------------------------------------------------------------- compute_baseline(segment=...)


def test_compute_baseline_segment_excludes_cross_segment():
    """跨段不比对：不分段时换表阶跃被误判（+39.4% > 30% 阈）；
    按换表点分段后只取新表段 → 偏离 ≈ 0（GOLD-045 教训）。"""
    stamps = _MONTH_END_STAMPS + ["2026-10-31T08:00:00+08:00"]
    values = [4000.0, 4100.0, 3950.0, 12000.0, 12200.0, 11900.0, 12100.0, 12000.0]
    readings = [
        _reading(
            meter_id="E-M-280",
            read_ts=s,
            cum_value=50000.0 + i * 100,
            period_value=v,
            source_row=101 + i,
        )
        for i, (s, v) in enumerate(zip(stamps, values))
    ]
    history, current = readings[:-1], readings[-1]
    change = MeterChange(
        meter_id="E-M-280",
        old_meter_no="E-M-280-OLD",
        new_meter_no="E-M-280",
        change_date=_ts("2026-06-10T00:00:00+08:00"),
        multiplier_before=1.0,
        multiplier_after=1.0,
        reason="到期轮换",
    )
    segments = segment_by_changes(readings, [change])
    assert len(segments) == 2

    # 不给 segment：跨段均值被旧表段拉低 → 误判候选（旧版行为不变）
    naive = compute_baseline(history, current)
    assert naive.enough_history is True
    assert naive.dev_ratio == pytest.approx(0.394, abs=0.01)
    assert abs(naive.dev_ratio) > 0.30

    # 给 segment：只取新表段 4 期 → 偏离 ≈ 0，跨段不比对
    segmented = compute_baseline(history, current, segment=segments[1])
    assert segmented.enough_history is True
    assert abs(segmented.dev_ratio) < 0.01
    assert segmented.baseline_periods == ("2026-06", "2026-07", "2026-08", "2026-09")


def test_compute_baseline_segment_matches_by_value():
    """段匹配按读数相等：另行构造的等值段对象同样命中。"""
    stamps = _MONTH_END_STAMPS
    values = [4000.0, 4100.0, 3950.0, 12000.0, 12200.0, 11900.0, 12100.0]
    history = [
        _reading(
            meter_id="E-M-280", read_ts=s, period_value=v, source_row=101 + i
        )
        for i, (s, v) in enumerate(zip(stamps, values))
    ]
    current = _reading(
        meter_id="E-M-280",
        read_ts="2026-10-31T08:00:00+08:00",
        period_value=12000.0,
        source_row=200,
    )
    # 注意 source_row 与 history 中对应读数一致（104 起），否则字段值不等
    segment = [
        _reading(
            meter_id="E-M-280", read_ts=s, period_value=v, source_row=104 + i
        )
        for i, (s, v) in enumerate(zip(stamps[3:], values[3:]))
    ]
    result = compute_baseline(history, current, segment=segment)
    assert result.baseline_periods == ("2026-06", "2026-07", "2026-08", "2026-09")
    assert result.dev_ratio == pytest.approx(-0.0041, abs=1e-3)


def test_compute_baseline_segment_none_keeps_old_behavior():
    """segment 缺省 None：与旧版行为完全一致（batch.py / 竖切依赖）。"""
    history = [
        _reading(
            read_ts=f"{d}T08:00:00+08:00", period_value=5000.0, source_row=101 + i
        )
        for i, d in enumerate(_WORKDAY_DATES)
    ]
    current = _reading(
        read_ts="2026-10-15T08:00:00+08:00", period_value=7500.0, source_row=201
    )
    without = compute_baseline(history, current)
    explicit = compute_baseline(history, current, segment=None)
    assert without == explicit
    assert without.enough_history is True
    assert without.dev_ratio == pytest.approx(0.5)  # (7500-5000)/5000


def test_compute_baseline_empty_segment_has_no_history():
    """空 segment → 段内无往期 → 基线不足（不硬判）。"""
    history = [
        _reading(
            read_ts=f"{d}T08:00:00+08:00", period_value=5000.0, source_row=101 + i
        )
        for i, d in enumerate(_WORKDAY_DATES)
    ]
    current = _reading(
        read_ts="2026-10-15T08:00:00+08:00", period_value=7500.0, source_row=201
    )
    result = compute_baseline(history, current, segment=[])
    assert result.enough_history is False
    assert "基线不足" in result.reason
