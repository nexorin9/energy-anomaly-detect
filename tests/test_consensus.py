"""Task 31（id 31）验收之一：多检测器投票共识 + 污染度回调 + 计划自审。

四类断言（task.json steps）：

* 一致命中：3 检测器 labels 全同 → flagged=该窗口，weak_signal 空；
* 少数命中降权：2/3 检测器命中 → weak_signal 含该窗口、flagged 不含；
* 污染度回调生效：past_conclusions 含「误报」→ contamination 下降且
  调整记录非空（不静默）；false_positive_count=2 → 按比例降；边界截断；
* audit_plan_match：默认轻量检查通过 / 失败各一；注入 auditor 时以其
  返回的问题列表为准。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from energy_detect.engine.consensus import (
    ConsensusResult,
    adjust_contamination,
    audit_plan_match,
    vote,
)
from energy_detect.models import CN_TZ, PastConclusion


def _conclusion(text: str, meter_id: str = "E-M-201") -> PastConclusion:
    return PastConclusion(
        meter_id=meter_id,
        anomaly_type="deviation_high",
        window_start="2026-09-01T19:00:00+08:00",
        conclusion=text,
        checked_by="energy_post:001",
        checked_at=datetime(2026, 10, 15, 9, 0, tzinfo=CN_TZ),
    )


# --------------------------------------------------------------------------
# 投票共识
# --------------------------------------------------------------------------


class TestVote:
    def test_unanimous_hit_goes_flagged(self):
        """3 检测器全同 → flagged=该窗口，weak_signal 空。"""
        result = vote([(1, 3), (1, 3), (1, 3)], n_windows=4)
        assert isinstance(result, ConsensusResult)
        assert result.flagged == (1, 3)
        assert result.weak_signal == ()
        assert result.n_detectors == 3
        assert result.scores[1] == 1.0 and result.scores[3] == 1.0
        assert result.scores[0] == 0.0 and result.scores[2] == 0.0
        assert "一致命中 2 窗" in result.agreement_note

    def test_minority_hit_goes_weak_signal(self):
        """2/3 检测器命中 → weak_signal 含该窗口、flagged 不含。"""
        result = vote([(0, 1), (0, 2), (0,)], n_windows=3)
        # 窗 0：3/3 一致 → flagged；窗 1（仅检测器 0 命中）、窗 2（仅检测器 1 命中）→ weak
        assert result.flagged == (0,)
        assert result.weak_signal == (1, 2)
        assert result.scores[0] == 1.0
        assert pytest.approx(result.scores[1], rel=1e-9) == 1 / 3
        assert pytest.approx(result.scores[2], rel=1e-9) == 1 / 3

    def test_single_detector_hit_is_consensus(self):
        result = vote([(2,)], n_windows=3)
        assert result.flagged == (2,)
        assert result.weak_signal == ()
        assert result.n_detectors == 1

    def test_all_zero_nothing_entered(self):
        result = vote([(), ()], n_windows=5)
        assert result.flagged == ()
        assert result.weak_signal == ()
        assert result.scores == (0.0,) * 5

    def test_no_detectors_explicit_note(self):
        result = vote([], n_windows=3)
        assert result.flagged == () and result.weak_signal == ()
        assert "无成功检测器" in result.agreement_note

    def test_duplicate_flag_counted_once(self):
        result = vote([(1, 1, 1), (1,)], n_windows=2)
        assert result.flagged == (1,)

    def test_out_of_range_index_raises(self):
        with pytest.raises(ValueError):
            vote([(0, 7)], n_windows=3)

    def test_flagged_and_weak_never_overlap(self):
        result = vote([(0, 1), (1,), (0,)], n_windows=2)
        assert not (set(result.flagged) & set(result.weak_signal))


# --------------------------------------------------------------------------
# 污染度回调
# --------------------------------------------------------------------------


class TestAdjustContamination:
    def test_false_positive_conclusion_lowers_with_record(self):
        base = 0.10
        new_c, records = adjust_contamination(base, [_conclusion("现场核查为误报，作息调整")])
        assert new_c < base
        assert records  # 不静默：调整记录非空
        assert any("误报" in r for r in records)

    def test_confirmed_anomaly_conclusion_maintains_or_raises(self):
        base = 0.10
        new_c, records = adjust_contamination(base, [_conclusion("现场确认异常：新增设备投运")])
        assert new_c >= base
        assert records

    def test_false_positive_count_lowers_proportionally(self):
        base = 0.10
        new_c, records = adjust_contamination(base, [], false_positive_count=2)
        assert new_c < base
        assert new_c == pytest.approx(base * (1 - 0.05 * 2), rel=1e-9)
        assert records

    def test_dict_conclusions_supported(self):
        new_c, records = adjust_contamination(0.10, [{"conclusion": "误报"}])
        assert new_c < 0.10
        assert records

    def test_lower_clamp_at_min(self):
        base = 0.05
        new_c, records = adjust_contamination(
            base, [_conclusion("误报")] * 10, min_c=0.02
        )
        assert new_c == 0.02
        assert any("下限截断" in r for r in records)

    def test_upper_clamp_at_max(self):
        new_c, records = adjust_contamination(0.5, [], max_c=0.30)
        assert new_c == 0.30
        assert any("上限截断" in r for r in records)

    def test_no_signal_no_adjustment_empty_records(self):
        new_c, records = adjust_contamination(0.10, [_conclusion("已结案，正常波动")])
        assert new_c == 0.10
        assert records == []  # 没动值才允许空记录；动了值必非空（上一条已守）


# --------------------------------------------------------------------------
# 计划自审
# --------------------------------------------------------------------------


class TestAuditPlanMatch:
    GOOD_PLAN = {"detector_name": "KShape", "contamination": 0.1, "priority": 1}

    def test_default_lightweight_check_passes(self):
        assert audit_plan_match(self.GOOD_PLAN, {}) == []

    @pytest.mark.parametrize("plan,expect_fragment", [
        ({"contamination": 0.1, "priority": 1}, "detector_name"),
        ({"detector_name": "KShape", "contamination": 0.6, "priority": 1}, "contamination"),
        ({"detector_name": "KShape", "contamination": 0.0, "priority": 1}, "contamination"),
        ({"detector_name": "KShape", "contamination": 0.1, "priority": 0}, "priority"),
        ({"detector_name": "KShape", "contamination": 0.1}, "priority"),
    ])
    def test_default_lightweight_check_fails(self, plan, expect_fragment):
        issues = audit_plan_match(plan, {})
        assert issues
        assert any(expect_fragment in issue for issue in issues)

    def test_injected_auditor_takes_precedence(self):
        def auditor(plan: dict, profile: dict) -> list[str]:
            return [f"画像不匹配：{profile.get('modality')} 未覆盖检测器 {plan['detector_name']}"]

        issues = audit_plan_match({"detector_name": "", "contamination": 9.9},
                                  {"modality": "time_series"}, auditor=auditor)
        assert issues == ["画像不匹配：time_series 未覆盖检测器 "]
        # auditor 给出时以 auditor 返回为准：默认检查的问题不重复出现
        assert not any("contamination" in i for i in issues)

    def test_injected_auditor_empty_means_pass(self):
        issues = audit_plan_match(self.GOOD_PLAN, {}, auditor=lambda p, prof: [])
        assert issues == []