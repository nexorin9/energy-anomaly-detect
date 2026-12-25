"""Task 22 验收：画像扩展（粒度 / 缺失率 / 季节性 / data_type 显式）。

覆盖四类：粒度识别、缺失率统计（按采样点）、季节性分档、
data_type 显式生效（profile_source='explicit'）。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from energy_detect.engine.profile import MeterProfile, profile_meter
from energy_detect.models import CN_TZ, MeterReading


def _reading(months_ago: int, value: float, meter_id: str = "E-M-201",
             source_row: int = 0, read_ts: datetime | None = None) -> MeterReading:
    ts = read_ts or datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ) - timedelta(days=30 * months_ago)
    return MeterReading(
        meter_id=meter_id,
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        read_ts=ts,
        cum_value=50000.0 + value * (12 - months_ago),
        period_value=value,
        multiplier=1.0,
        status="normal",
        source_row=source_row or (101 + (12 - months_ago)),
    )


def _monthly_readings(count: int = 10, value: float = 5000.0) -> list[MeterReading]:
    """count 期月度读数（间隔约 30 天），值带轻微确定性波动。"""
    out = []
    for i in range(count):
        ts = datetime(2026, 1, 28, 8, 0, tzinfo=CN_TZ) + timedelta(days=30 * i)
        out.append(_reading(0, value + (i % 3) * 40, read_ts=ts, source_row=101 + i))
    return out


class TestGranularity:
    def test_monthly_inferred(self):
        profile = profile_meter(_monthly_readings(10))
        assert profile.granularity == "monthly"

    def test_daily_inferred(self):
        readings = [
            _reading(0, 5000.0 + i, read_ts=datetime(2026, 10, 1, 8, 0, tzinfo=CN_TZ) + timedelta(days=i),
                     source_row=201 + i)
            for i in range(14)
        ]
        profile = profile_meter(readings)
        assert profile.granularity == "daily"

    def test_single_reading_is_monthly(self):
        profile = profile_meter([_reading(0, 5000.0)])
        assert profile.granularity == "monthly"


class TestMissingRate:
    def test_missing_rate_by_grid(self):
        """期望 12 期网格、只有 8 期读数 → 缺失率 4/12 ≈ 0.333 > 0.30。"""
        profile = profile_meter(_monthly_readings(8), grid_periods=12)
        assert profile.missing_rate == pytest.approx(4 / 12, abs=1e-6)
        assert profile.insufficient is True

    def test_complete_grid_no_missing(self):
        profile = profile_meter(_monthly_readings(12), grid_periods=12)
        assert profile.missing_rate == pytest.approx(0.0)
        assert profile.insufficient is False

    def test_missing_rate_is_per_sampling_point_not_per_row(self):
        """缺失率按采样点（期）统计：同一期重复行不重复计缺失。"""
        readings = _monthly_readings(10)
        doubled = readings + [readings[3]]  # 同一 read_ts 的重复行
        profile = profile_meter(doubled, grid_periods=10)
        # 期数仍是 10 → 缺失率 0（n_samples 才反映行数）
        assert profile.missing_rate == pytest.approx(0.0)
        assert profile.n_samples == 11

    def test_inferred_grid_from_span(self):
        """缺省网格按首末期间跨度推断：1–8 月只有 6 期读数 → 缺 2/8。"""
        readings = [r for i, r in enumerate(_monthly_readings(10)) if i not in (2, 5)]
        profile = profile_meter(readings)
        # 首 2026-01-28 末 2026-10-28 → 跨度 10 期，现有 8 期 → 缺 2/10
        assert profile.missing_rate == pytest.approx(2 / 10, abs=1e-6)

    def test_insufficient_threshold_boundary(self):
        profile = profile_meter(_monthly_readings(9), grid_periods=12, missing_rate_max=0.25)
        # 缺 3/12 = 0.25，不超阈（> 才算）
        assert profile.insufficient is False
        profile2 = profile_meter(_monthly_readings(8), grid_periods=12, missing_rate_max=0.25)
        # 缺 4/12 ≈ 0.333 > 0.25
        assert profile2.insufficient is True


class TestSeasonality:
    def _daily_pattern(self, base: list[float]) -> list[MeterReading]:
        """4 周 × 5 个工作日 = 20 条日粒度读数，weekday 相位值由 base 给定。"""
        readings = []
        start = datetime(2026, 10, 5, 8, 0, tzinfo=CN_TZ)  # 周一
        for i in range(20):
            ts = start + timedelta(days=i)
            readings.append(
                _reading(0, base[ts.weekday()], read_ts=ts, source_row=301 + i)
            )
        return readings

    def test_strong_seasonality(self):
        # 周一 9000 / 周二 1000 / 其余 5000 → 相位均值 CV ≈ 0.5 > 0.40
        profile = profile_meter(self._daily_pattern([9000, 1000, 5000, 5000, 5000, 5000, 5000]))
        assert profile.seasonality == "strong"
        assert profile.granularity == "daily"

    def test_moderate_seasonality(self):
        # 7 个相位组均值 [7000,3500,5000,4500,5500,5000,5000] → CV ≈ 0.19 ∈ (0.15, 0.40]
        profile = profile_meter(self._daily_pattern([7000, 3500, 5000, 4500, 5500, 5000, 5000]))
        assert profile.seasonality == "moderate"

    def test_weak_seasonality(self):
        # 全相位同值 → CV ≈ 0 < 0.15
        profile = profile_meter(self._daily_pattern([5000] * 7))
        assert profile.seasonality == "weak"

    def test_weak_when_fewer_than_two_phase_groups(self):
        # 样本太少（每相位 <2）→ weak
        profile = profile_meter(self._daily_pattern([9000, 1000, 5000, 5000, 5000, 5000, 5000])[:5])
        assert profile.seasonality == "weak"

    def test_monthly_seasonality_is_valid_bucket(self):
        profile = profile_meter(_monthly_readings(10))
        assert profile.seasonality in ("weak", "moderate", "strong")


class TestExplicitDataType:
    def test_data_type_explicit_time_series(self):
        profile = profile_meter(_monthly_readings(6))
        assert profile.data_type == "time_series"
        assert profile.profile_source == "explicit"
        assert profile.n_features == 1

    def test_empty_readings_raise(self):
        with pytest.raises(ValueError):
            profile_meter([])

    def test_available_history_periods_excludes_latest(self):
        profile = profile_meter(_monthly_readings(10))
        assert profile.available_history_periods == 9  # 10 期 − 最新 1 期

    def test_fields_aligned_with_readings(self):
        readings = _monthly_readings(6)
        profile = profile_meter(readings)
        assert profile.meter_id == "E-M-201"
        assert profile.energy_type == "electric"
        assert profile.unit == "kWh"
        assert len(profile.values) == 6
        assert profile.values == tuple(r.period_value for r in readings)
        assert profile.source_rows == tuple(r.source_row for r in readings)
        assert profile.read_ts[0] == readings[0].read_ts

    def test_to_dict_flat(self):
        profile = profile_meter(_monthly_readings(6))
        d = profile.to_dict()
        assert d["data_type"] == "time_series"
        assert d["profile_source"] == "explicit"
        assert "values" not in d  # 不落业务明细全文