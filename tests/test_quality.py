"""Task 31（id 31）验收之二：三指标质量门控（separation / agreement / stability）。

四类断言（task.json steps）：

* 三指标计算：构造 scores/labels/per_detector_scores 手算对照（容差 1e-9）；
  agreement 用两个一致与两个矛盾的检测器分数各一；
* 低可信降级：stability≈0（分数全并列）→ verdict='low'、low_confidence=True；
  quality_gate 逐条对应；
* 空 / 单检测器边界：per_detector_scores=[] → agreement=1.0 不报错；
  labels 全 0 → separation 有定义（不除零）；
* verdict 三档边界（≥0.66 / ≥0.33 / 其余）。

算法照源 ``github_ref/pyod/pyod/utils/_quality_metrics.py:38 compute_quality``
（separation / stability 公式与截断逐条对齐；agreement 的 <2 检测器兜底
与 verdict 阈值按本轮任务书，见模块 docstring 偏差记录）。
"""

from __future__ import annotations

import math

import pytest
from scipy.stats import spearmanr

from energy_detect.engine.quality import (
    QualityResult,
    compute_quality,
    quality_gate,
    verdict_from_overall,
)

# --------------------------------------------------------------------------
# 手算对照用例
# --------------------------------------------------------------------------

SCORES = [2.5, 2.5, 2.0, 2.0, 2.0]
LABELS = [1, 1, 0, 0, 0]
# 两个排序完全一致（Spearman ρ=1）的检测器分数
CONSISTENT_DETECTORS = [[10.0, 8.0, 6.0, 4.0, 2.0], [9.0, 7.0, 6.0, 3.0, 1.0]]
# 两个完全矛盾（Spearman ρ=-1 → 截 0）的检测器分数
CONTRADICTORY_DETECTORS = [[1.0, 2.0, 3.0, 4.0, 5.0], [5.0, 4.0, 3.0, 2.0, 1.0]]


def _expected_separation(scores, labels):
    hit = [s for s, lab in zip(scores, labels) if lab == 1]
    rest = [s for s, lab in zip(scores, labels) if lab == 0]
    return min(max(sum(hit) / len(hit) / (sum(rest) / len(rest)) - 1.0, 0.0), 1.0)


def _expected_stability(scores, labels):
    k = sum(labels)
    ordered = sorted(scores, reverse=True)
    gap = ordered[k - 1] - ordered[k]
    mean = sum(scores) / len(scores)
    std = math.sqrt(sum((s - mean) ** 2 for s in scores) / len(scores))  # ddof=0，照源
    return 0.0 if std == 0.0 else min(max(gap / std, 0.0), 1.0)


class TestThreeMetrics:
    def test_separation_agreement_stability_hand_computed(self):
        result = compute_quality(SCORES, LABELS, CONSISTENT_DETECTORS)
        # separation：命中组均分 2.5 vs 其余组均分 2.0 → 2.5/2.0-1 = 0.25
        assert result.separation == pytest.approx(0.25, abs=1e-9)
        assert result.separation == pytest.approx(_expected_separation(SCORES, LABELS), abs=1e-9)
        # agreement：两检测器 Spearman ρ=1（独立用 scipy 复核）
        rho, _ = spearmanr(CONSISTENT_DETECTORS[0], CONSISTENT_DETECTORS[1])
        assert result.agreement == pytest.approx(max(0.0, float(rho)), abs=1e-9)
        assert result.agreement == pytest.approx(1.0, abs=1e-9)
        # stability：k=2，降序 [2.5,2.5,2,2,2]，gap=0.5，std=√0.06 → 截断到 1.0
        expected = _expected_stability(SCORES, LABELS)
        assert expected == pytest.approx(1.0, abs=1e-9)
        assert result.stability == pytest.approx(expected, abs=1e-9)
        # overall = 三者均值；(0.25+1+1)/3 = 0.75 ≥ 0.66 → high
        assert result.overall == pytest.approx((0.25 + 1.0 + 1.0) / 3.0, abs=1e-9)
        assert result.verdict == "high"
        assert result.low_confidence is False
        assert "separation=" in result.explanation

    def test_contradictory_detectors_agreement_zero(self):
        result = compute_quality(SCORES, LABELS, CONTRADICTORY_DETECTORS)
        rho, _ = spearmanr(CONTRADICTORY_DETECTORS[0], CONTRADICTORY_DETECTORS[1])
        assert rho == pytest.approx(-1.0, abs=1e-9)
        assert result.agreement == pytest.approx(0.0, abs=1e-9)  # 负相关截 0
        # overall = (0.25 + 0 + 1)/3 ≈ 0.4167 → medium
        assert result.verdict == "medium"
        assert result.low_confidence is False

    def test_mixed_detectors_agreement_is_pairwise_mean(self):
        # 一个递减（[10,8,6,4,2]）一个递增（[1,2,3,4,5]）→ ρ=-1 → 截 0
        detectors = [CONSISTENT_DETECTORS[0], CONTRADICTORY_DETECTORS[0]]
        result = compute_quality(SCORES, LABELS, detectors)
        rho, _ = spearmanr(detectors[0], detectors[1])
        assert rho == pytest.approx(-1.0, abs=1e-9)
        assert result.agreement == pytest.approx(0.0, abs=1e-9)


# --------------------------------------------------------------------------
# 低可信降级
# --------------------------------------------------------------------------


class TestLowConfidenceGate:
    def test_tied_scores_low_confidence(self):
        """分数全并列 → stability=0、separation=0、agreement=0（ρ 非有限）→ low。"""
        result = compute_quality([5.0, 5.0, 5.0, 5.0], [1, 0, 0, 0],
                                 [[5.0, 5.0, 5.0, 5.0], [5.0, 5.0, 5.0, 5.0]])
        assert result.stability == 0.0  # std=0 → 0.0（照源）
        assert result.separation == 0.0  # 5/5-1=0
        assert result.agreement == 0.0  # 并列分数 ρ=NaN → 0
        assert result.verdict == "low"
        assert result.low_confidence is True
        assert "人工复核" in result.explanation

    def test_quality_gate_maps_low_confidence_per_item(self):
        high = compute_quality(SCORES, LABELS, CONSISTENT_DETECTORS)
        low = compute_quality([5.0, 5.0, 5.0, 5.0], [1, 0, 0, 0],
                              [[5.0] * 4, [5.0] * 4])
        assert quality_gate([high, low]) == [False, True]
        assert quality_gate([]) == []


# --------------------------------------------------------------------------
# 空 / 单检测器 / 全 0 标签边界
# --------------------------------------------------------------------------


class TestBoundary:
    def test_empty_detector_list_agreement_one(self):
        result = compute_quality(SCORES, LABELS, [])
        assert result.agreement == 1.0  # <2 个检测器 → 1.0，不报错
        assert result.verdict in ("high", "medium", "low")

    def test_single_detector_agreement_one(self):
        result = compute_quality(SCORES, LABELS, [CONSISTENT_DETECTORS[0]])
        assert result.agreement == 1.0

    def test_all_zero_labels_separation_defined(self):
        """labels 全 0 → separation=0.0（照源短路，不除零）。"""
        result = compute_quality([1.0, 2.0, 3.0], [0, 0, 0], [])
        assert result.separation == 0.0
        assert result.stability == 0.0  # n_anomalies=0 → 0.0
        assert result.agreement == 1.0  # 空检测器列表 → 1.0
        assert result.overall == pytest.approx((0.0 + 1.0 + 0.0) / 3.0, abs=1e-9)
        assert result.verdict == "medium"  # 1/3 ≥ 0.33：边界有定义，不炸

    def test_all_one_labels_separation_defined(self):
        result = compute_quality([1.0, 2.0, 3.0], [1, 1, 1], [])
        assert result.separation == 0.0  # 全命中无其余组 → 0.0（照源）
        assert result.stability == 0.0

    def test_length_mismatch_raises(self):
        with pytest.raises(ValueError):
            compute_quality([1.0, 2.0], [1, 0, 1], [])
        with pytest.raises(ValueError):
            compute_quality(SCORES, LABELS, [[1.0, 2.0]])

    def test_nonfinite_scores_no_nan(self):
        result = compute_quality([float("nan"), 2.0, 2.0], [1, 0, 0], [])
        assert result.separation == 0.0
        assert result.stability == 0.0
        assert not math.isnan(result.overall)


# --------------------------------------------------------------------------
# verdict 三档边界
# --------------------------------------------------------------------------


class TestVerdictBoundaries:
    @pytest.mark.parametrize("overall,expected", [
        (1.0, "high"),
        (0.66, "high"),        # ≥0.66 含等号 → high
        (0.6599999, "medium"),
        (0.33, "medium"),      # ≥0.33 含等号 → medium
        (0.3299999, "low"),
        (0.0, "low"),
    ])
    def test_threshold_mapping(self, overall, expected):
        assert verdict_from_overall(overall) == expected

    def test_end_to_end_high_verdict(self):
        """极端分离用例：separation=stability=1、agreement=1 → overall=1 → high。"""
        scores = [100.0, 1.0, 1.0, 1.0, 1.0]
        labels = [1, 0, 0, 0, 0]
        result = compute_quality(scores, labels, [scores])
        assert result.separation == pytest.approx(1.0, abs=1e-9)  # 100/1-1 截断
        gap = 99.0
        mean = sum(scores) / 5
        std = math.sqrt(sum((s - mean) ** 2 for s in scores) / 5)
        assert result.stability == pytest.approx(min(gap / std, 1.0), abs=1e-9)
        assert result.agreement == 1.0
        assert result.overall == pytest.approx(1.0, abs=1e-9)
        assert result.verdict == "high"
        assert result.low_confidence is False

    def test_quality_result_rejects_inconsistent_low_confidence(self):
        with pytest.raises(ValueError):
            QualityResult(
                separation=0.0, agreement=0.0, stability=0.0, overall=0.0,
                verdict="high", explanation="", low_confidence=True,
            )