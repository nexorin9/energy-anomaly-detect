# -*- coding: utf-8 -*-
"""Task 32 验收：阈值法基线对比（差集可点回行号 + 坏表/拒判互补性数值）。

断言四块（对应 task.json id 32 steps 与 spec.md「判定可证伪 · 附加报告」）：

1. 差集条目可点回行号：每条 FP/FN（内核多出 / 基线多出）带 case_id +
   source_row，且 source_row 与金标准 case 的 current.source_row 一致；
   报告 markdown 中同样能查到这些行号。
2. 互补性比例有具体数值：坏表分流比例 == 1.0（13/13）；基线对坏表的
   误报数与静默漏过数都是实测具体数字。
   **与 steps 措辞的偏差（如实记录）**：steps 期望「基线误报坏表数 > 0」，
   但金标准 13 例坏表的环比偏差全部 ≤2.4% 或上期为 0（零值率坏表），
   阈值法基线实测误报 **0** 例、静默漏过 **13** 例——基线不是「报错了」
   而是「没有坏表概念，坏表直接消失」。本测试断言实测值（误报==0 且
   漏过==13>0），不编造 >0 的误报数；报告 §3 已如实写明。
3. 基线行为单测：环比 >20% flagged / <20% 不 flagged / 恰好 20% 不 flagged /
   无上期不硬判 / 上期为 0 不硬判。
4. 同输入同输出结构：threshold_baseline 与 assess_case 的出参都含
   meter_id/period/dev_ratio/direction/source_row 五个字段（结构可比对）。
"""

from __future__ import annotations

import importlib.util
import dataclasses
from datetime import datetime
from pathlib import Path

import pytest

from energy_detect.models import CN_TZ, MeterReading
from energy_detect.verdict.baseline_threshold import (
    THRESHOLD_RATIO,
    ThresholdBaselineResult,
    threshold_baseline,
)
from energy_detect.verdict.kernel import (
    OUTCOME_ABSTAINED,
    OUTCOME_ANOMALY,
    OUTCOME_KNOWN_FAULT,
    KernelAssessment,
    _readings_from_case,
    assess_case,
    load_gold_cases,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT_ROOT / "scripts"


def _load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def cmp_mod():
    return _load_script("make_baseline_compare")


@pytest.fixture(scope="module")
def comparison(cmp_mod):
    """63 例双跑一次（模块级缓存；内核 seed=42 确定性）。"""
    return cmp_mod.compute_comparison()


def _mk_reading(value: float, day: int, row: int, meter_id: str = "E-TEST") -> MeterReading:
    return MeterReading(
        meter_id=meter_id,
        building_code="B-01",
        dept_code="D-01",
        energy_type="electric",
        unit="kWh",
        read_ts=datetime(2026, 10, day, 8, 0, tzinfo=CN_TZ),
        cum_value=0.0,
        period_value=value,
        source_row=row,
    )


# ---------------------------------------------------------------------------
# 3. 基线行为单测
# ---------------------------------------------------------------------------

class TestThresholdBaselineBehavior:
    def test_dev_above_threshold_flagged(self):
        readings = [_mk_reading(1000.0, 1, 101), _mk_reading(1300.0, 2, 102)]
        r = threshold_baseline(readings)
        assert r.flagged is True
        assert r.dev_ratio == pytest.approx(0.30)
        assert r.direction == "high"
        assert "超过阈值" in r.reason

    def test_dev_below_threshold_not_flagged(self):
        readings = [_mk_reading(1000.0, 1, 101), _mk_reading(1100.0, 2, 102)]
        r = threshold_baseline(readings)
        assert r.flagged is False
        assert r.dev_ratio == pytest.approx(0.10)
        assert "未超阈值" in r.reason

    def test_dev_exactly_at_threshold_not_flagged(self):
        # 门槛是「> 20% 即报」，恰好 20% 不报
        readings = [_mk_reading(1000.0, 1, 101), _mk_reading(1200.0, 2, 102)]
        r = threshold_baseline(readings)
        assert r.flagged is False
        assert r.dev_ratio == pytest.approx(THRESHOLD_RATIO)

    def test_negative_dev_flagged_direction_low(self):
        readings = [_mk_reading(1000.0, 1, 101), _mk_reading(700.0, 2, 102)]
        r = threshold_baseline(readings)
        assert r.flagged is True
        assert r.direction == "low"

    def test_no_previous_not_hard_judged(self):
        readings = [_mk_reading(1300.0, 2, 102)]
        r = threshold_baseline(readings)
        assert r.flagged is False
        assert r.dev_ratio is None
        assert r.reason == "无上期，基线不可比"
        assert r.source_row == 102  # 不硬判也保留可点回行号

    def test_previous_zero_not_hard_judged(self):
        readings = [_mk_reading(0.0, 1, 101), _mk_reading(500.0, 2, 102)]
        r = threshold_baseline(readings)
        assert r.flagged is False
        assert r.dev_ratio is None
        assert r.reason == "上期为 0 无法算环比"

    def test_empty_readings_not_hard_judged(self):
        r = threshold_baseline([])
        assert r.flagged is False
        assert r.reason == "无读数，基线不可比"

    def test_uses_last_two_readings_and_current_source_row(self):
        # 历史 + 本期升序：上期 = 倒数第二条，出参取本期 meter_id/period/source_row
        readings = [
            _mk_reading(900.0, 1, 101),
            _mk_reading(950.0, 2, 102),
            _mk_reading(1300.0, 3, 103, meter_id="E-FINAL"),
        ]
        r = threshold_baseline(readings)
        assert r.meter_id == "E-FINAL"
        assert r.period == "2026-10"
        assert r.source_row == 103
        assert r.dev_ratio == pytest.approx((1300.0 - 950.0) / 950.0)


# ---------------------------------------------------------------------------
# 4. 同输入同输出结构
# ---------------------------------------------------------------------------

class TestComparableOutputStructure:
    REQUIRED_FIELDS = {"meter_id", "period", "dev_ratio", "direction", "source_row"}

    def test_baseline_result_has_shared_fields(self):
        names = {f.name for f in dataclasses.fields(ThresholdBaselineResult)}
        assert self.REQUIRED_FIELDS <= names

    def test_kernel_assessment_has_shared_fields(self):
        names = {f.name for f in dataclasses.fields(KernelAssessment)}
        assert self.REQUIRED_FIELDS <= names

    def test_same_input_produces_both_structures(self):
        # 同一份 readings 分别喂给两边，五个共有字段都在且身份字段一致
        case = next(
            c for c in load_gold_cases() if c["case_id"] == "GOLD-001"
        )
        readings, meta = _readings_from_case(case)
        base = threshold_baseline(readings)
        kern = assess_case(
            readings,
            schedules=meta["schedules"],
            changes=meta["changes"],
            platform_period_value=meta["platform_period_value"],
            unbound_reason=meta["unbound_reason"],
            bound=not meta["unbound_reason"],
            grid_periods=meta["grid_periods"],
        )
        for obj in (base, kern):
            for field_name in self.REQUIRED_FIELDS:
                assert hasattr(obj, field_name), field_name
        # 身份字段（点回源行的键）两边一致；dev_ratio 口径不同属预期
        # （内核 = 对基线均值，基线 = 对上期环比）
        assert base.meter_id == kern.meter_id == "E-M-201"
        assert base.period == kern.period == "2026-10"
        assert base.source_row == kern.source_row == 107
        assert base.dev_ratio is not None and kern.dev_ratio is not None
        assert base.direction == kern.direction == "high"


# ---------------------------------------------------------------------------
# 1. 差集条目可点回行号
# ---------------------------------------------------------------------------

class TestDiffEntriesTraceable:
    def test_every_diff_entry_has_case_id_and_source_row(self, comparison):
        # 两个差集（内核多出 / 基线多出）每条都带 case_id + source_row，
        # 且 source_row 与金标准 current.source_row 一致（可点回抄表源行）
        gold_rows = {
            c["case_id"]: int((c["input"].get("current") or {}).get("source_row", 0))
            for c in load_gold_cases()
        }
        for group in (comparison["kernel_only"], comparison["baseline_only"]):
            for r in group:
                assert r["case_id"]
                assert "source_row" in r and isinstance(r["source_row"], int)
                assert r["source_row"] == gold_rows[r["case_id"]]
                assert r["baseline_source_row"] == r["source_row"]
                assert r["kernel_source_row"] == r["source_row"]

    def test_baseline_only_entries_are_all_fp(self, comparison):
        # 基线多出的 9 例全部金标准非异常（= 基线误报），逐例可点回行号
        only = comparison["baseline_only"]
        assert len(only) == 9
        assert all(r["expected"] != OUTCOME_ANOMALY for r in only)
        assert {r["case_id"] for r in only} == {
            "GOLD-022", "GOLD-023", "GOLD-024", "GOLD-025", "GOLD-027",
            "GOLD-028", "GOLD-029", "GOLD-030", "GOLD-050",
        }

    def test_kernel_only_empty_on_gold(self, comparison):
        # 内核判异常的 15 例基线全部报出 → 内核多出（基线漏掉）为空集；
        # 结构仍保证每条带 case_id + source_row（上方已断言通用性）
        assert comparison["kernel_only"] == []
        kernel_hit_ids = {r["case_id"] for r in comparison["kernel_hits"]}
        assert kernel_hit_ids == {f"GOLD-{i:03d}" for i in range(1, 16)}

    def test_report_markdown_contains_traceable_rows(self, cmp_mod, comparison):
        report = cmp_mod.render_report(comparison)
        assert "case_id" in report and "源行号" in report
        for r in comparison["baseline_only"]:
            assert r["case_id"] in report
            assert str(r["source_row"]) in report
        # 坏表逐例表同样带行号
        for r in comparison["fault_rows"]:
            assert r["case_id"] in report


# ---------------------------------------------------------------------------
# 2. 互补性比例有具体数值
# ---------------------------------------------------------------------------

class TestComplementarityNumbers:
    def test_kernel_fault_diversion_ratio_is_one(self, comparison):
        fault_rows = comparison["fault_rows"]
        assert len(fault_rows) == 13  # 金标准坏表集规模
        assert comparison["fault_ratio"] == 1.0
        assert len(comparison["kernel_fault_correct"]) == 13
        assert all(r["kernel_outcome"] == OUTCOME_KNOWN_FAULT for r in fault_rows)

    def test_baseline_fault_numbers_are_concrete(self, comparison):
        # 实测：基线把 0 例坏表误报成异常（坏表环比偏差全部 ≤2.4% 或上期为 0），
        # 但 13 例全部静默漏过、无一挂账——「无分流语义」的量化就是这两个数
        assert len(comparison["baseline_fault_flagged"]) == 0
        silent = 13 - len(comparison["baseline_fault_flagged"])
        assert silent == 13 > 0
        zero_prev = [
            r for r in comparison["fault_rows"] if "上期为 0" in r["baseline_reason"]
        ]
        assert len(zero_prev) == 3  # GOLD-037/038/039 零值率坏表，环比算不出

    def test_abstain_complementarity_numbers(self, comparison):
        abstain_rows = comparison["abstain_rows"]
        assert len(abstain_rows) == 17
        assert len(comparison["kernel_abstain_correct"]) == 17  # 内核 17/17 拒判
        flagged = comparison["baseline_abstain_flagged"]
        assert len(flagged) == 1  # 基线误报 1 例（无拒判语义）
        assert flagged[0]["case_id"] == "GOLD-050"
        assert flagged[0]["source_row"] == 106

    def test_precision_recall_summary_numbers(self, comparison):
        km, bm = comparison["kernel_metrics"], comparison["baseline_metrics"]
        # 内核：以 expected_verdict 为 truth，异常类 precision/recall 双 1.0
        assert (km["tp"], km["fp"], km["fn"]) == (15, 0, 0)
        assert km["precision"] == 1.0 and km["recall"] == 1.0
        # 基线：flagged=24 中 9 例误报 → precision 15/24=0.625，recall 15/15=1.0
        assert (bm["tp"], bm["fp"], bm["fn"]) == (15, 9, 0)
        assert bm["precision"] == pytest.approx(0.625)
        assert bm["recall"] == 1.0

    def test_report_states_purpose_and_numbers(self, cmp_mod, comparison):
        report = cmp_mod.render_report(comparison)
        # 报告头注明对比目的（不是证明本产品更好看）
        assert "多出来的到底是什么" in report
        assert "不是为了证明本产品更好看" in report
        assert "13/13" in report
        assert "0.6250" in report
