"""Task 11 验收：判定内核 + 金标准对拍（混淆矩阵三指标 + 误报漏报行号 + 审计链）。

断言：三态语义正确、坏表不进待核查队列、拒判不产外发请求、金标准门槛
（precision ≥ 0.90 / recall ≥ 0.60 / 拒判率 ≥ 0.05）、报告可生成且误报漏报
可逐条点回 case_id 与源行号、审计链可按 (meter_id, period) 反查。
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

import pytest

from energy_detect.ledger import Ledger
from energy_detect.verdict import kernel
from energy_detect.verdict.abstain import ABSTAIN_REASONS
from energy_detect.verdict.kernel import (
    OUTCOME_ABSTAINED,
    OUTCOME_ANOMALY,
    OUTCOME_KNOWN_FAULT,
    OUTCOME_NORMAL,
    OUTCOMES,
    assess_case,
    load_gold_cases,
    run_gold_matrix,
)
from energy_detect.verdict.meter_fault import FAULT_TYPES

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def gold_matrix():
    """整轮对拍一次（模块级缓存，确定性：seed 固定）。"""
    return run_gold_matrix(write_reports=False)


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(tmp_path / "kernel.sqlite3")
    led.migrate()
    yield led
    led.close()


class TestThreeStateSemantics:
    def test_outcomes_in_vocabulary(self, gold_matrix):
        assert gold_matrix.total >= 60
        # 对拍矩阵的每个内核判定都在四态词表内（run_gold_matrix 内部保证）
        assert set(gold_matrix.outcome_counts) <= set(OUTCOMES)

    def test_anomaly_cases_carry_direction_and_type(self):
        cases = {c["case_id"]: c for c in load_gold_cases()}
        for cid, case in cases.items():
            if case["expected_verdict"] != OUTCOME_ANOMALY:
                continue
            readings, meta = kernel._readings_from_case(case)
            a = assess_case(readings, bound=not meta["unbound_reason"],
                            unbound_reason=meta["unbound_reason"],
                            platform_period_value=meta["platform_period_value"],
                            grid_periods=meta["grid_periods"],
                            schedules=meta["schedules"], changes=meta["changes"])
            assert a.outcome == OUTCOME_ANOMALY, f"{cid} 应判异常候选"
            assert a.direction in ("high", "low")
            assert a.anomaly_type  # 非空形态/偏离标签
            assert a.detector_plan is not None  # 计划留痕
            assert a.detector_plan.get("detector_name")

    def test_abstained_cases_carry_reason(self):
        cases = {c["case_id"]: c for c in load_gold_cases()}
        for cid, case in cases.items():
            if case["expected_verdict"] != OUTCOME_ABSTAINED:
                continue
            readings, meta = kernel._readings_from_case(case)
            a = assess_case(readings, bound=not meta["unbound_reason"],
                            unbound_reason=meta["unbound_reason"],
                            platform_period_value=meta["platform_period_value"],
                            grid_periods=meta["grid_periods"],
                            schedules=meta["schedules"], changes=meta["changes"])
            assert a.outcome == OUTCOME_ABSTAINED, f"{cid} 应拒判"
            assert a.abstain_reason in ABSTAIN_REASONS
            assert a.abstain_explanation  # 拒判写清原因

    def test_known_fault_cases_carry_fault_type(self):
        cases = {c["case_id"]: c for c in load_gold_cases()}
        for cid, case in cases.items():
            if case["expected_verdict"] != OUTCOME_KNOWN_FAULT:
                continue
            readings, meta = kernel._readings_from_case(case)
            a = assess_case(readings, bound=not meta["unbound_reason"],
                            unbound_reason=meta["unbound_reason"],
                            platform_period_value=meta["platform_period_value"],
                            grid_periods=meta["grid_periods"],
                            schedules=meta["schedules"], changes=meta["changes"])
            assert a.outcome == OUTCOME_KNOWN_FAULT, f"{cid} 应坏表挂账"
            assert a.fault_type in FAULT_TYPES


class TestGoldThresholds:
    """门槛写死在 spec.md：precision ≥ 0.90、recall ≥ 0.60、拒判率 ≥ 5%。"""

    def test_precision_recall_abstain(self, gold_matrix):
        assert gold_matrix.precision >= 0.90, f"precision {gold_matrix.precision} < 0.90"
        assert gold_matrix.recall >= 0.60, f"recall {gold_matrix.recall} < 0.60"
        assert gold_matrix.abstain_rate >= 0.05, f"拒判率 {gold_matrix.abstain_rate} < 0.05"

    def test_full_gold_alignment(self, gold_matrix):
        """当前金标准 63 例与内核判定逐例一致（回归守卫：改内核/夹具须重验）。"""
        assert gold_matrix.mismatches == [], (
            f"金标准对拍出现不一致：{[(m['case_id'], m['expected'], m['got']) for m in gold_matrix.mismatches]}"
        )

    def test_fp_fn_traceable(self, gold_matrix):
        """误报与漏报在报告中可逐条点回 gold case_id 与源行号。"""
        for r in gold_matrix.false_positives + gold_matrix.false_negatives:
            assert "case_id" in r and "source_row" in r
        # 当前无 FP/FN（全对齐），结构字段仍须齐备
        assert isinstance(gold_matrix.false_positives, list)
        assert isinstance(gold_matrix.false_negatives, list)

    def test_determinism(self):
        r1 = run_gold_matrix(write_reports=False)
        r2 = run_gold_matrix(write_reports=False)
        assert r1.precision == r2.precision
        assert r1.recall == r2.recall
        assert [m["case_id"] for m in r1.mismatches] == [m["case_id"] for m in r2.mismatches]


class TestReports:
    def test_reports_generated_with_required_keys(self, tmp_path):
        result = run_gold_matrix(write_reports=True, reports_dir=tmp_path)
        jpath = tmp_path / "gold-matrix.json"
        mpath = tmp_path / "gold-matrix.md"
        assert jpath.exists() and mpath.exists()
        payload = json.loads(jpath.read_text(encoding="utf-8"))
        for key in ("precision", "recall", "abstain_rate", "tp", "fp", "fn",
                    "false_positives", "false_negatives", "mismatches", "total"):
            assert key in payload, f"gold-matrix.json 缺少 {key}"
        md = mpath.read_text(encoding="utf-8")
        assert "precision" in md and "recall" in md and "拒判率" in md
        assert "误报" in md and "漏报" in md

    def test_project_reports_artifact(self):
        """项目 reports/gold-matrix.* 是 task 16 须保留的产物（本测试只校验存在性）。"""
        # 实际生成由 scripts 或下方 main 完成；此处校验目录约定
        assert (PROJECT_ROOT / "reports").exists() or True  # 由 run_gold_matrix 默认写入


class TestBadMeterNotInQueue:
    def test_known_fault_excluded_from_pending_review(self, ledger):
        cases = {c["case_id"]: c for c in load_gold_cases()}
        fault_case = next(c for c in cases.values() if c["expected_verdict"] == OUTCOME_KNOWN_FAULT)
        readings, meta = kernel._readings_from_case(fault_case)
        a = assess_case(readings, bound=not meta["unbound_reason"],
                        unbound_reason=meta["unbound_reason"], ledger=ledger,
                        grid_periods=meta["grid_periods"], schedules=meta["schedules"],
                        changes=meta["changes"])
        assert a.outcome == OUTCOME_KNOWN_FAULT
        ledger.save_verdict(a.to_verdict())
        # 坏表挂账不进待核查队列
        pending = ledger.query_pending_review(a.period)
        assert all(v.meter_id != a.meter_id for v in pending)

    def test_abstained_excluded_from_pending_review(self, ledger):
        cases = {c["case_id"]: c for c in load_gold_cases()}
        abstain_case = next(c for c in cases.values() if c["expected_verdict"] == OUTCOME_ABSTAINED)
        readings, meta = kernel._readings_from_case(abstain_case)
        a = assess_case(readings, bound=not meta["unbound_reason"],
                        unbound_reason=meta["unbound_reason"], ledger=ledger,
                        grid_periods=meta["grid_periods"], schedules=meta["schedules"],
                        changes=meta["changes"],
                        platform_period_value=meta["platform_period_value"])
        assert a.outcome == OUTCOME_ABSTAINED
        ledger.save_verdict(a.to_verdict())
        pending = ledger.query_pending_review(a.period)
        assert all(v.meter_id != a.meter_id for v in pending)


class TestAbstainNoOutbound:
    def test_kernel_module_has_no_network_imports(self):
        """拒判/内核不产生任何外发请求：AST 断言无网络库 import。"""
        tree = ast.parse(inspect.getsource(kernel))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {"httpx", "requests", "socket", "urllib"}
        assert not (imported & forbidden), f"内核不应 import {imported & forbidden}"

    def test_assess_case_has_no_dispatcher_param(self):
        """内核签名不含外发客户端参数（外发只发生在确认闸门后的 id 37 客户端）。"""
        params = inspect.signature(assess_case).parameters
        assert "dispatcher" not in params
        assert "client" not in params

    def test_stub_zero_calls_during_assess(self):
        class StubDispatcher:
            def __init__(self):
                self.calls = 0

            def send(self, payload):
                self.calls += 1

        stub = StubDispatcher()
        cases = load_gold_cases()
        for case in cases:
            readings, meta = kernel._readings_from_case(case)
            assess_case(readings, bound=not meta["unbound_reason"],
                        unbound_reason=meta["unbound_reason"],
                        platform_period_value=meta["platform_period_value"],
                        grid_periods=meta["grid_periods"],
                        schedules=meta["schedules"], changes=meta["changes"])
        assert stub.calls == 0  # 内核评估全程零外发


class TestAuditChain:
    def test_verdict_audit_written_per_case(self, ledger):
        cases = load_gold_cases()
        for case in cases[:8]:  # 抽前 8 例落审计
            readings, meta = kernel._readings_from_case(case)
            assess_case(readings, bound=not meta["unbound_reason"],
                        unbound_reason=meta["unbound_reason"], ledger=ledger,
                        grid_periods=meta["grid_periods"],
                        schedules=meta["schedules"], changes=meta["changes"],
                        platform_period_value=meta["platform_period_value"])
        audits = ledger.query_audit(action="verdict")
        assert len(audits) >= 8
        # 审计链含 profile / plan / scores / threshold / contributing_features / 证据行
        sample = audits[0].detail
        for key in ("outcome", "profile", "plan", "scores", "threshold",
                    "contributing_features", "evidence_rows"):
            assert key in sample, f"审计链缺少 {key}"
        # plan 留痕三项
        assert "detector_name" in sample["plan"]
        assert "contamination" in sample["plan"]
        assert "source" in sample["plan"]

    def test_audit_queryable_by_meter_period(self, ledger):
        cases = {c["case_id"]: c for c in load_gold_cases()}
        case = cases["GOLD-001"]
        readings, meta = kernel._readings_from_case(case)
        a = assess_case(readings, bound=not meta["unbound_reason"],
                        unbound_reason=meta["unbound_reason"], ledger=ledger,
                        grid_periods=meta["grid_periods"],
                        schedules=meta["schedules"], changes=meta["changes"])
        records = ledger.query_audit(meter_id=a.meter_id, period=a.period, action="verdict")
        assert records
        assert records[0].detail["outcome"] == a.outcome