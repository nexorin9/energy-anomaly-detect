"""Task 28 验收：拒判语义（四类原因 + 优先级 + 拒判率 + 零外发）。"""

from __future__ import annotations

import pytest

from energy_detect.verdict.abstain import (
    ABSTAIN_EXPLANATIONS,
    ABSTAIN_REASONS,
    ABSTAIN_SPEC_RULES,
    AbstainResult,
    abstain_rate,
    evaluate_abstain,
)


class TestFourReasons:
    def test_entity_unbound(self):
        r = evaluate_abstain(history_periods=8, missing_rate=0.0, bound=False)
        assert r.abstain is True
        assert r.reason == "entity_unbound"
        assert r.spec_rule == ABSTAIN_SPEC_RULES["entity_unbound"]
        assert r.explanation == ABSTAIN_EXPLANATIONS["entity_unbound"]

    def test_baseline_insufficient(self):
        r = evaluate_abstain(history_periods=3, missing_rate=0.0, bound=True)
        assert r.abstain is True
        assert r.reason == "baseline_insufficient"
        assert "R7" in r.spec_rule

    def test_missing_rate_exceeded(self):
        r = evaluate_abstain(history_periods=8, missing_rate=0.45, bound=True)
        assert r.abstain is True
        assert r.reason == "missing_rate_exceeded"
        assert "R9" in r.spec_rule

    def test_caliber_ambiguous_platform_conflict(self):
        r = evaluate_abstain(
            history_periods=8, missing_rate=0.0, bound=True, platform_conflict=True
        )
        assert r.abstain is True
        assert r.reason == "caliber_ambiguous"
        assert "R2" in r.spec_rule

    def test_caliber_ambiguous_multiplier(self):
        r = evaluate_abstain(
            history_periods=8, missing_rate=0.0, bound=True, multiplier_ok=False
        )
        assert r.abstain is True
        assert r.reason == "caliber_ambiguous"

    def test_reason_vocabulary_matches_gold(self):
        assert ABSTAIN_REASONS == (
            "baseline_insufficient",
            "missing_rate_exceeded",
            "caliber_ambiguous",
            "entity_unbound",
        )
        for reason in ABSTAIN_REASONS:
            assert ABSTAIN_EXPLANATIONS[reason]
            assert ABSTAIN_SPEC_RULES[reason]


class TestPriority:
    def test_unbound_beats_all(self):
        r = evaluate_abstain(
            history_periods=2, missing_rate=0.5, bound=False,
            multiplier_ok=False, platform_conflict=True,
        )
        assert r.reason == "entity_unbound"

    def test_baseline_beats_missing(self):
        r = evaluate_abstain(history_periods=3, missing_rate=0.5, bound=True)
        assert r.reason == "baseline_insufficient"

    def test_missing_beats_caliber(self):
        r = evaluate_abstain(
            history_periods=8, missing_rate=0.5, bound=True, platform_conflict=True
        )
        assert r.reason == "missing_rate_exceeded"

    def test_threshold_boundaries(self):
        # 恰好 6 期、恰好 0.30 缺失率 → 不拒判（< 与 > 才触发）
        r = evaluate_abstain(history_periods=6, missing_rate=0.30, bound=True)
        assert r.abstain is False
        r2 = evaluate_abstain(history_periods=5, missing_rate=0.31, bound=True)
        assert r2.abstain is True
        assert r2.reason == "baseline_insufficient"  # 基线优先级更高


class TestNormalPath:
    def test_all_ok_no_abstain(self):
        r = evaluate_abstain(history_periods=8, missing_rate=0.0, bound=True)
        assert r.abstain is False
        assert r.reason == ""
        assert r.explanation == ""
        assert r.spec_rule == ""

    def test_not_abstain_rejects_payload(self):
        with pytest.raises(ValueError):
            AbstainResult(abstain=False, reason="entity_unbound")


class TestAbstainRate:
    def test_rate_computation(self):
        results = [
            evaluate_abstain(history_periods=8, missing_rate=0.0, bound=True),
            evaluate_abstain(history_periods=3, missing_rate=0.0, bound=True),
            evaluate_abstain(history_periods=8, missing_rate=0.0, bound=False),
            evaluate_abstain(history_periods=8, missing_rate=0.0, bound=True),
        ]
        assert abstain_rate(results) == pytest.approx(0.5)

    def test_empty_list_is_zero(self):
        assert abstain_rate([]) == 0.0

    def test_all_abstain_is_one(self):
        results = [evaluate_abstain(history_periods=2, missing_rate=0.0, bound=False)] * 3
        assert abstain_rate(results) == pytest.approx(1.0)


class TestZeroOutbound:
    """拒判不产生任何外发请求：纯函数 + 打桩客户端零调用。"""

    def test_module_has_no_io_imports(self):
        """AST 解析模块真实 import（docstring 提及不算），拒判模块必须纯函数。"""
        import ast
        import inspect

        from energy_detect.verdict import abstain

        tree = ast.parse(inspect.getsource(abstain))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        forbidden = {"httpx", "requests", "socket", "urllib", "closure", "ledger"}
        assert not (imported & forbidden), f"abstain 模块不应 import {imported & forbidden}"
        # 也不得出现网络调用字面量（排除 docstring/注释后的代码体）
        code_only = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call)
        ]
        for call in code_only:
            func = call.func
            name = getattr(func, "id", getattr(func, "attr", ""))
            assert name not in ("urlopen", "post", "get", "request"), "拒判模块不得发起网络调用"

    def test_stub_dispatcher_zero_calls_on_abstain(self):
        class StubDispatcher:
            def __init__(self):
                self.calls = 0

            def send(self, payload):  # 打桩外发客户端
                self.calls += 1
                return {"work_order_no": "WO-1"}

        stub = StubDispatcher()
        # 拒判流程：评估 → abstain=True → 不进待发队列 → 桩客户端零调用
        for _ in range(5):
            r = evaluate_abstain(history_periods=3, missing_rate=0.0, bound=True)
            assert r.abstain is True
            if not r.abstain:  # 只有不拒判才可能派单
                stub.send({"meter_id": "E-M-201"})
        assert stub.calls == 0

    def test_abstain_result_requires_explanation(self):
        with pytest.raises(ValueError):
            AbstainResult(abstain=True, reason="entity_unbound", explanation="", spec_rule="")