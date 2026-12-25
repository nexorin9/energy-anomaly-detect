"""Task 26 验收：逐条解释（engine/explain.py）。

源语义对照（只读真源，不 import）：

- ``github_ref/pyod/pyod/utils/ad_engine.py:809 explain_findings``：
  percentile = mean(scores <= score)*100（:862）、label = anomaly if
  score > threshold（:863）、narrative 含分数/百分位/阈值；
- ``github_ref/pyod/pyod/utils/_quality_metrics.py:280
  feature_contributions``：top-5 |z| 降序、entry 字段形状、
  direction = 'high' if signed_z >= 0 else 'low'（:351-352）。

院内差异：特征名换中文窗口标签；z 用窗口内自身历史（不跨表计混算）；
证据行 source_row 可点回抄表原表行号；样本不足 → z 留空标 absolute。
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from energy_detect.engine.detectors import DetectorRunResult
from energy_detect.engine.explain import (
    Contribution,
    Explanation,
    explain_results,
    explain_window,
)
from energy_detect.engine.windows import Window
from energy_detect.models import MeterReading

# --------------------------------------------------------------------------
# 构造件
# --------------------------------------------------------------------------


def make_readings(
    meter_id: str = "M001",
    n: int = 15,
    start_row: int = 2,
    values: list[float] | None = None,
) -> list[MeterReading]:
    """n 条按日升序的读数（source_row 从 start_row 起连续编号）。"""
    t0 = datetime(2026, 9, 1)
    out = []
    for i in range(n):
        v = values[i] if values is not None else 10.0 + i
        out.append(
            MeterReading(
                meter_id=meter_id,
                building_code="B1",
                dept_code="D001",
                energy_type="electric",
                unit="kWh",
                read_ts=t0 + timedelta(days=i),
                cum_value=100.0 + 10.0 * i,
                period_value=v,
                source_row=start_row + i,
            )
        )
    return out


def make_window(readings: list[MeterReading], start_idx: int, size: int = 3) -> Window:
    chunk = readings[start_idx : start_idx + size]
    return Window(
        meter_id=chunk[0].meter_id,
        period=chunk[-1].period,
        window_start=chunk[0].read_ts,
        window_end=chunk[-1].read_ts,
        start_idx=start_idx,
        source_row=chunk[0].source_row,
        values=tuple(r.period_value for r in chunk),
    )


HISTORY = [8.0, 9.0, 10.0, 11.0, 12.0]  # 均值 10，总体标准差 sqrt(2)
HIST_MEAN = 10.0
HIST_STD = math.sqrt(2.0)


# --------------------------------------------------------------------------
# 方向判定：signed_z >= 0 → high、< 0 → low
# --------------------------------------------------------------------------


def test_direction_high_and_low():
    readings = make_readings(values=[12.0] * 8 + [8.0] * 7)
    high_window = make_window(readings, 0, 3)  # 值 12 → signed_z > 0
    low_window = make_window(readings, 8, 3)  # 值 8 → signed_z < 0
    exp_high = explain_window(
        "M001", "2026-09", high_window, 10.0, 1.0, 0.9, 0.5, HISTORY, readings
    )
    exp_low = explain_window(
        "M001", "2026-09", low_window, 10.0, 1.0, 0.9, 0.5, HISTORY, readings
    )
    assert exp_high.basis == "window_z"
    assert all(c.direction == "high" for c in exp_high.contributing_features)
    assert all(c.direction == "low" for c in exp_low.contributing_features)
    # z_score 存绝对值（照源 feature_contributions :350）
    assert all(c.z_score is not None and c.z_score > 0 for c in exp_high.contributing_features)


def test_direction_boundary_signed_z_zero_is_high():
    # signed_z == 0 → 'high'（照源 >= 0 判 high）
    readings = make_readings(values=[10.0] * 15)
    window = make_window(readings, 0, 3)
    exp = explain_window("M001", "2026-09", window, 10.0, 1.0, 0.9, 0.5, HISTORY, readings)
    assert exp.basis == "window_z"
    for c in exp.contributing_features:
        assert c.z_score == pytest.approx(0.0, abs=1e-12)
        assert c.direction == "high"


# --------------------------------------------------------------------------
# z 分计算：窗口内自身历史，与手算一致（容差 1e-9）；不跨表计混算
# --------------------------------------------------------------------------


def test_z_matches_hand_computation_within_1e9():
    values = [11.0, 10.0 + math.sqrt(2.0), 9.0]
    readings = make_readings(values=values + [10.0] * 12)
    window = make_window(readings, 0, 3)
    exp = explain_window("M001", "2026-09", window, 10.0, 1.0, 0.9, 0.5, HISTORY, readings)
    hand = [(v - HIST_MEAN) / HIST_STD for v in values]  # 手算 signed z
    by_feature = {c.feature: c for c in exp.contributing_features}
    for j, hz in enumerate(hand):
        c = by_feature[j]
        assert c.z_score == pytest.approx(abs(hz), abs=1e-9)
        assert c.mean == pytest.approx(HIST_MEAN, abs=1e-9)
        # 证据行 z 存 signed（院内扩展：点回时可看方向）
        assert exp.evidence_rows[j].z == pytest.approx(hz, abs=1e-9)
        assert c.direction == ("high" if hz >= 0 else "low")


def test_z_uses_own_history_not_other_meters():
    # 同一窗口值，换另一表计的历史 → z 只随 history_values 变，
    # meter_id 只是批次标签，不跨表计混算
    readings_a = make_readings(meter_id="M001", values=[12.0, 12.0, 12.0] + [10.0] * 12)
    readings_b = make_readings(meter_id="M002", values=[12.0, 12.0, 12.0] + [10.0] * 12)
    win_a = make_window(readings_a, 0, 3)
    win_b = make_window(readings_b, 0, 3)
    exp_a = explain_window("M001", "2026-09", win_a, 10.0, 1.0, 0.9, 0.5, HISTORY, readings_a)
    other_history = [100.0, 101.0, 102.0, 103.0, 104.0]  # M002 自己的历史
    exp_b = explain_window("M002", "2026-09", win_b, 10.0, 1.0, 0.9, 0.5, other_history, readings_b)
    za = exp_a.contributing_features[0].z_score
    zb = exp_b.contributing_features[0].z_score
    assert za == pytest.approx(abs((12.0 - 10.0) / HIST_STD), abs=1e-9)
    # other_history 均值 102、总体标准差同为 sqrt(2)
    assert zb == pytest.approx(abs((12.0 - 102.0) / HIST_STD), abs=1e-9)
    assert za != zb


# --------------------------------------------------------------------------
# 证据行与 source_row 一致（可点回抄表原表行号）；行数 = 窗口长度
# --------------------------------------------------------------------------


def test_evidence_rows_source_row_clickable_back():
    readings = make_readings(start_row=102, n=15)  # 源行号 102..116
    window = make_window(readings, 5, 4)
    exp = explain_window("M001", "2026-09", window, 10.0, 1.0, 0.9, 0.5, HISTORY, readings)
    assert len(exp.evidence_rows) == window.size == 4
    for j, row in enumerate(exp.evidence_rows):
        src = readings[5 + j]
        assert row.source_row == src.source_row  # 点回原表行号
        assert row.ts == src.read_ts
        assert row.value == pytest.approx(window.values[j])
        assert row.baseline == pytest.approx(10.0)
    # 贡献特征的中文标签带对应采样点日期
    names = {c.feature: c.name for c in exp.contributing_features}
    assert names[0] == f"窗口第 1 点 {readings[5].read_ts:%Y-%m-%d}"


def test_misaligned_readings_raise():
    readings = make_readings(n=6)
    # 手工越界窗口：start_idx=4 + 5 个采样点 > 6 条读数
    over_window = Window(
        meter_id="M001",
        period="2026-09",
        window_start=readings[4].read_ts,
        window_end=readings[5].read_ts,
        start_idx=4,
        source_row=readings[4].source_row,
        values=(10.0, 11.0, 12.0, 13.0, 14.0),
    )
    with pytest.raises(ValueError, match="窗口越界"):
        explain_window("M001", "2026-09", over_window, 10.0, 1.0, 0.9, 0.5, HISTORY, readings)
    # 数值错位（窗口值与读数不符）→ 显式报错不静默点错行
    bad_window = Window(
        meter_id="M001",
        period="2026-09",
        window_start=readings[0].read_ts,
        window_end=readings[2].read_ts,
        start_idx=0,
        source_row=readings[0].source_row,
        values=(99.0, 99.0, 99.0),
    )
    with pytest.raises(ValueError, match="错位"):
        explain_window("M001", "2026-09", bad_window, 10.0, 1.0, 0.9, 0.5, HISTORY, readings)


# --------------------------------------------------------------------------
# 样本不足 → basis='absolute'，z 全留空
# --------------------------------------------------------------------------


def test_insufficient_history_marks_absolute():
    readings = make_readings(values=[13.0, 11.0, 9.0] + [10.0] * 12)
    window = make_window(readings, 0, 3)
    # history_values 为空
    exp_empty = explain_window("M001", "2026-09", window, 10.0, 1.0, 0.9, 0.5, [], readings)
    assert exp_empty.basis == "absolute"
    assert all(c.z_score is None for c in exp_empty.contributing_features)
    assert all(r.z is None for r in exp_empty.evidence_rows)
    # 历史全同值（方差 0）
    exp_const = explain_window(
        "M001", "2026-09", window, 10.0, 1.0, 0.9, 0.5, [5.0, 5.0, 5.0, 5.0], readings
    )
    assert exp_const.basis == "absolute"
    assert all(c.z_score is None for c in exp_const.contributing_features)
    # absolute 口径：按 |value - baseline_mean| 降序（13 偏离 3 → 第一）
    assert [c.feature for c in exp_empty.contributing_features] == [0, 1, 2]
    assert exp_empty.contributing_features[0].direction == "high"
    assert exp_empty.contributing_features[2].direction == "low"
    assert "绝对偏离" in exp_empty.narrative


# --------------------------------------------------------------------------
# top-5 |z| 降序；percentile / label / narrative 合理
# --------------------------------------------------------------------------


def test_contributing_features_top5_abs_z_descending():
    values = [10.0 + 0.3 * (i % 5) - 0.6 for i in range(12)]  # 制造不同 |z|
    readings = make_readings(values=values, n=len(values))
    window = make_window(readings, 0, 12)
    exp = explain_window("M001", "2026-09", window, 10.0, 1.0, 0.9, 0.5, HISTORY, readings)
    contribs = exp.contributing_features
    assert len(contribs) == 5
    mags = [c.z_score for c in contribs]
    assert all(mags[i] >= mags[i + 1] for i in range(len(mags) - 1))  # |z| 降序
    assert all(0 <= c.feature < 12 for c in contribs)
    assert isinstance(contribs[0], Contribution)


def test_percentile_label_and_narrative():
    readings = make_readings(values=[12.0] * 15)
    window = make_window(readings, 0, 3)
    all_scores = [0.1, 0.2, 0.3, 0.4, 0.87, 0.9]
    score, threshold = 0.87, 0.62
    exp = explain_window(
        "M001", "2026-09", window, 10.0, 1.0, score, threshold, HISTORY, readings,
        all_scores=all_scores,
    )
    hand_pctile = sum(1 for s in all_scores if s <= score) / len(all_scores) * 100.0
    assert exp.percentile == pytest.approx(hand_pctile, abs=1e-9)  # mean(scores<=score)*100
    assert exp.label == "anomaly"  # score > threshold
    assert exp.score == pytest.approx(score)
    assert f"{score:.4f}" in exp.narrative
    assert f"{hand_pctile:.1f}%" in exp.narrative
    assert f"{threshold:.4f}" in exp.narrative
    assert "anomaly" in exp.narrative
    # 正常侧：score <= threshold → normal
    exp_norm = explain_window(
        "M001", "2026-09", window, 10.0, 1.0, 0.3, threshold, HISTORY, readings,
        all_scores=all_scores,
    )
    assert exp_norm.label == "normal"
    assert "normal" in exp_norm.narrative
    assert isinstance(exp_norm, Explanation)


# --------------------------------------------------------------------------
# explain_results：超阈窗口逐条产出；失败结果跳过并留痕
# --------------------------------------------------------------------------


def test_explain_results_skips_failed_and_explains_over_threshold():
    readings = make_readings(values=[10.0, 10.5, 11.0, 11.5, 12.0, 12.5, 13.0] + [10.0] * 8)
    windows = [make_window(readings, i * 2, 3) for i in range(3)]  # 起点 0/2/4
    good = DetectorRunResult(
        detector_name="iforest",
        window_scores=(0.9, 0.2, 0.95),  # 第 1/3 窗超阈 0.5
        labels=(1, 0, 1),
        threshold=0.5,
    )
    failed = DetectorRunResult(
        detector_name="nonexistent",
        window_scores=(),
        labels=(),
        threshold=0.0,
        failed=True,
        error="ValueError: Unknown detector 'nonexistent'",
    )
    log: list[str] = []
    exps = explain_results(
        [failed, good], windows, 10.0, 1.0, "M001", "2026-09", HISTORY, readings,
        failed_log=log,
    )
    assert len(exps) == 2  # 失败结果跳过；两个超阈窗各产出一条
    assert [e.score for e in exps] == pytest.approx([0.9, 0.95])
    assert all(e.label == "anomaly" for e in exps)
    # percentile = mean(scores <= score)*100：0.9 → 2/3；0.95 → 3/3
    assert exps[0].percentile == pytest.approx(2.0 / 3.0 * 100.0, abs=1e-9)
    assert exps[1].percentile == pytest.approx(100.0, abs=1e-9)
    assert log == ["nonexistent: ValueError: Unknown detector 'nonexistent'"]


def test_explain_results_length_mismatch_raises():
    readings = make_readings(n=10)
    windows = [make_window(readings, 0, 3)]
    bad = DetectorRunResult("ecod", (0.1, 0.2, 0.3), (0, 0, 0), 0.5)
    with pytest.raises(ValueError, match="不一致"):
        explain_results([bad], windows, 10.0, 1.0, "M001", "2026-09", HISTORY, readings)