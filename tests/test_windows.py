"""Task 23 验收：滑窗管线 + 窗口分回时间戳（对照 _ts_utils.py 语义）。

对照基线：内联复刻 ``github_ref/pyod/pyod/models/_ts_utils.py:28
sliding_windows`` 与 ``:50 map_scores_to_timestamps`` 的算法（build_mode=adapt，
github_ref 只读、不 import），断言同一分数序列下窗口起止与时间戳映射逐点一致。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pytest

from energy_detect.engine.windows import (
    Window,
    map_window_scores,
    sliding_windows,
    window_params_for,
)
from energy_detect.models import CN_TZ, MeterReading


# ----------------------------------------------------------------------
# 对照基线：源 _ts_utils.py 算法的内联复刻（只读参考，不 import）
# ----------------------------------------------------------------------

def _ref_sliding_windows(X: np.ndarray, window_size: int, step: int = 1) -> np.ndarray:
    """复刻 github_ref/pyod/pyod/models/_ts_utils.py:28 sliding_windows。"""
    n_timestamps, n_channels = X.shape
    n_windows = max(0, (n_timestamps - window_size) // step + 1)
    windows = np.empty((n_windows, window_size * n_channels))
    for i in range(n_windows):
        start = i * step
        windows[i] = X[start:start + window_size].ravel()
    return windows


def _ref_map_scores_to_timestamps(
    window_scores: np.ndarray, window_size: int, step: int,
    n_timestamps: int, aggregation: str = "max",
):
    """复刻 github_ref/pyod/pyod/models/_ts_utils.py:50 map_scores_to_timestamps。"""
    scores = np.full(n_timestamps, np.nan)
    counts = np.zeros(n_timestamps)
    for i, score in enumerate(window_scores):
        start = i * step
        end = min(start + window_size, n_timestamps)
        if aggregation == "max":
            for j in range(start, end):
                if np.isnan(scores[j]) or score > scores[j]:
                    scores[j] = score
        else:  # mean
            for j in range(start, end):
                if np.isnan(scores[j]):
                    scores[j] = score
                else:
                    scores[j] += score
                counts[j] += 1
    if aggregation == "mean":
        mask = counts > 0
        scores[mask] /= counts[mask]
    valid_mask = ~np.isnan(scores)
    return scores, valid_mask


# ----------------------------------------------------------------------
# 读数构造
# ----------------------------------------------------------------------

def _readings(count: int = 10, start_month: int = 1) -> list[MeterReading]:
    out = []
    for i in range(count):
        ts = datetime(2026, start_month, 28, 8, 0, tzinfo=CN_TZ) + timedelta(days=30 * i)
        out.append(
            MeterReading(
                meter_id="E-M-201",
                building_code="门诊𬭸楼",
                dept_code="KF-01",
                energy_type="electric",
                unit="kWh",
                read_ts=ts,
                cum_value=50000.0 + 5000.0 * (i + 1),
                period_value=5000.0 + i * 100.0,
                multiplier=1.0,
                status="normal",
                source_row=101 + i,
            )
        )
    return out


def _matrix(readings: list[MeterReading]) -> np.ndarray:
    return np.array([[r.period_value] for r in readings], dtype=np.float64)


class TestWindowCountFormula:
    def test_step1_window_count(self):
        readings = _readings(10)
        windows, dropped = sliding_windows(readings, window_size=3, step=1)
        assert len(windows) == 8  # (10-3)//1+1
        assert dropped == 0

    def test_step2_window_count(self):
        readings = _readings(10)
        windows, _ = sliding_windows(readings, window_size=3, step=2)
        assert len(windows) == 4  # (10-3)//2+1

    def test_window_smaller_than_series_min(self):
        readings = _readings(2)
        windows, dropped = sliding_windows(readings, window_size=3, step=1)
        assert windows == []
        assert dropped == 0

    def test_invalid_params_raise(self):
        readings = _readings(6)
        with pytest.raises(ValueError):
            sliding_windows(readings, window_size=0)
        with pytest.raises(ValueError):
            sliding_windows(readings, window_size=3, step=0)


class TestComparisonWithSource:
    """同一分数序列下，窗口与时间戳映射必须逐点可复算（对照源语义）。"""

    @pytest.mark.parametrize("step", [1, 2])
    @pytest.mark.parametrize("aggregation", ["max", "mean"])
    def test_windows_and_mapping_match_source(self, step: int, aggregation: str):
        readings = _readings(10)
        X = _matrix(readings)
        window_size = 3

        # 源算法
        ref_windows = _ref_sliding_windows(X, window_size, step)
        ref_scores_raw = np.linspace(0.1, 0.9, len(ref_windows))
        ref_mapped, ref_valid = _ref_map_scores_to_timestamps(
            ref_scores_raw, window_size, step, len(readings), aggregation
        )

        # 本产品算法
        windows, dropped = sliding_windows(readings, window_size, step)
        assert dropped == 0
        assert len(windows) == len(ref_windows)

        # 窗口逐点对齐：起始下标、窗口值、时间轴
        for i, (w, ref_row) in enumerate(zip(windows, ref_windows)):
            assert w.start_idx == i * step
            assert w.values == tuple(ref_row.tolist())
            assert w.window_start == readings[w.start_idx].read_ts
            assert w.window_end == readings[w.start_idx + window_size - 1].read_ts
            assert w.period == readings[w.start_idx + window_size - 1].period
            assert w.meter_id == "E-M-201"

        # 映射逐点一致
        mapped, valid = map_window_scores(
            readings, windows, ref_scores_raw.tolist(), aggregation
        )
        assert valid == list(ref_valid)
        for j in range(len(readings)):
            if ref_valid[j]:
                assert mapped[j] == pytest.approx(float(ref_mapped[j]), abs=1e-12)
            else:
                assert mapped[j] is None

    def test_source_row_clickable(self):
        """映射后每个窗口都能点回抄表源行号（source_row 取窗口内首行）。"""
        readings = _readings(8)
        windows, _ = sliding_windows(readings, window_size=3, step=2)
        for w in windows:
            first = readings[w.start_idx]
            assert w.source_row == first.source_row
            assert w.values[0] == first.period_value


class TestChangeBoundary:
    def test_windows_crossing_change_boundary_dropped(self):
        """窗口不得跨换表点边界：跨界窗口丢弃并计数。"""
        readings = _readings(10)
        # 换表点落在第 4、5 行之间（read_ts[4] 当日）
        boundary = readings[4].read_ts
        windows, dropped = sliding_windows(
            readings, window_size=3, step=1, change_boundaries=[boundary]
        )
        assert dropped > 0
        for w in windows:
            # 任何保留窗口都不得跨越边界
            assert not (w.window_start < boundary <= w.window_end)
        # 无边界时窗口数 = 8，有边界时减少
        all_windows, _ = sliding_windows(readings, window_size=3, step=1)
        assert len(windows) == len(all_windows) - dropped

    def test_no_boundary_keeps_all(self):
        readings = _readings(10)
        windows, dropped = sliding_windows(readings, window_size=3, step=1, change_boundaries=[])
        assert len(windows) == 8
        assert dropped == 0

    def test_boundary_outside_window_not_dropped(self):
        """边界不在窗口内部（首行之前/末行之后）不丢弃。"""
        readings = _readings(10)
        # 边界恰为窗口首行当口（first_ts < boundary 不成立）→ 不跨界
        boundary = readings[0].read_ts
        windows, dropped = sliding_windows(
            readings, window_size=3, step=1, change_boundaries=[boundary]
        )
        assert dropped == 0
        assert len(windows) == 8


class TestWindowParams:
    def test_monthly_params(self):
        assert window_params_for("monthly") == (3, 1)

    def test_daily_params(self):
        assert window_params_for("daily") == (7, 1)

    def test_unknown_granularity_defaults_monthly(self):
        assert window_params_for("hourly") == (3, 1)


class TestMappingErrors:
    def test_invalid_aggregation(self):
        readings = _readings(6)
        windows, _ = sliding_windows(readings, window_size=3, step=1)
        with pytest.raises(ValueError):
            map_window_scores(readings, windows, [0.5] * len(windows), "median")

    def test_length_mismatch(self):
        readings = _readings(6)
        windows, _ = sliding_windows(readings, window_size=3, step=1)
        with pytest.raises(ValueError):
            map_window_scores(readings, windows, [0.5], "max")

    def test_uncovered_points_invalid(self):
        """step 较大时首尾无窗口覆盖的点 valid_mask=False、分数 None。"""
        readings = _readings(10)
        windows, _ = sliding_windows(readings, window_size=3, step=3)
        # (10-3)//3+1 = 3 个窗口：覆盖 [0,3) [3,6) [6,9) → 第 9 点无覆盖
        mapped, valid = map_window_scores(readings, windows, [0.1, 0.5, 0.9], "max")
        assert valid[-1] is False
        assert mapped[-1] is None
        assert valid[0] is True