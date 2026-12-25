"""Task 30（id 30）验收：领域归因翻译（受限候选集 + 措辞禁令 + 证据约束）。

四类断言（task.json steps）：

* 候选数上限 ≤3：桩返回 5 个候选 → 只收 3，多余拒绝；
* 违规词被拒：桩返回含「浪费」的候选 → 丢弃并降级模板
  （mode='template-fallback'），rejected_candidates 记录；
* 越界候选被拒：桩返回候选集外的 reason → 拒绝并记录，不入库；
* 无证据候选不入库：桩返回 source_rows=[] 的候选 → 拒绝；
  cited_source_rows 均可在 evidence_source_rows 中找到。

另覆盖：gateway=None → 模板降级；past_conclusion 作上下文进 prompt；
anomaly_type=constant（坏表类）→ 无候选集，直接模板；网关三类错误降级。
"""

from __future__ import annotations

from typing import Any

import pytest

from energy_detect.gateway.model_gateway import (
    ModelError,
    ModelUnavailable,
    SchemaValidationError,
)
from energy_detect.verdict.attribution import (
    ALLOWED_FRAMINGS,
    BANNED_WORDS,
    CANDIDATE_REASONS,
    NEXT_CHECKS,
    AttributionResult,
    attribute,
)

EVIDENCE_ROWS = [101, 102, 103, 104]
DEV_HIGH_CANDIDATES = CANDIDATE_REASONS[("deviation_high", "high")]


class StubGateway:
    """假网关桩：记录 prompt / schema / 调用次数，按桩返回或抛错。"""

    model = "stub-model"
    base_url_host = "stub.invalid"

    def __init__(self, hypotheses: list[dict[str, Any]] | None = None,
                 exc: Exception | None = None):
        self.hypotheses = hypotheses if hypotheses is not None else []
        self.exc = exc
        self.calls = 0
        self.prompts: list[str] = []
        self.schemas: list[dict] = []
        self.purposes: list[str] = []

    def complete_json(self, prompt: str, schema: dict, *, purpose: str = "") -> dict:
        self.calls += 1
        self.prompts.append(prompt)
        self.schemas.append(schema)
        self.purposes.append(purpose)
        if self.exc is not None:
            raise self.exc
        return {"hypotheses": self.hypotheses}


def _hypo(reason: str, rows: list[int] | None = None,
          checks: list[str] | None = None) -> dict[str, Any]:
    return {
        "reason": reason,
        "next_checks": checks if checks is not None else ["建议核查现场记录"],
        "source_rows": rows if rows is not None else [101],
    }


# --------------------------------------------------------------------------
# 模型路径：受限候选集内产出
# --------------------------------------------------------------------------


class TestModelPath:
    def test_in_set_candidates_accepted(self):
        gateway = StubGateway([
            _hypo(DEV_HIGH_CANDIDATES[0], [101]),
            _hypo(DEV_HIGH_CANDIDATES[1], [102, 999]),  # 999 不在证据行内，被过滤
            _hypo(DEV_HIGH_CANDIDATES[2], [103]),
        ])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert isinstance(result, AttributionResult)
        assert result.mode == "model"
        assert result.hypothesis == DEV_HIGH_CANDIDATES[:3]
        assert len(result.next_checks) == len(result.hypothesis)  # 一一对应
        # cited_source_rows 均可在 evidence_source_rows 中找到
        assert set(result.cited_source_rows) <= set(EVIDENCE_ROWS)
        assert 102 in result.cited_source_rows and 999 not in result.cited_source_rows
        assert result.rejected_candidates == ()
        assert gateway.calls == 1
        assert "hypotheses" in gateway.schemas[0].get("required", [])

    def test_candidate_cap_three(self):
        """桩返回 5 个候选 → 只收 3，多余拒绝并记录。"""
        gateway = StubGateway([_hypo(r, [101]) for r in DEV_HIGH_CANDIDATES])
        assert len(DEV_HIGH_CANDIDATES) == 5
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "model"
        assert len(result.hypothesis) == 3
        assert result.hypothesis == tuple(DEV_HIGH_CANDIDATES[:3])
        assert len(result.rejected_candidates) == 2
        assert all("超出上限" in text for text in result.rejected_candidates)

    def test_max_candidates_custom(self):
        gateway = StubGateway([_hypo(r, [101]) for r in DEV_HIGH_CANDIDATES])
        result = attribute(
            "deviation_high", "high", EVIDENCE_ROWS, gateway=gateway, max_candidates=2
        )
        assert len(result.hypothesis) == 2

    def test_missing_model_checks_fall_back_to_next_checks_table(self):
        gateway = StubGateway([_hypo(DEV_HIGH_CANDIDATES[0], [101], checks=[])])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "model"
        assert result.next_checks[0] == NEXT_CHECKS[DEV_HIGH_CANDIDATES[0]]


# --------------------------------------------------------------------------
# 违规词被拒 → 降级模板
# --------------------------------------------------------------------------


class TestBannedWords:
    def test_banned_candidate_degrades_to_template(self):
        gateway = StubGateway([
            _hypo("疑似夜间空调启停变化"),
            _hypo("疑似浪费电力"),  # 含「浪费」
        ])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "template-fallback"  # 降级不静默：mode 标记
        assert any("浪费" in text for text in result.rejected_candidates)
        # 输出不含任何定性词
        for text in (*result.hypothesis, *(c for checks in result.next_checks for c in checks)):
            assert not any(word in text for word in BANNED_WORDS)
        # 模板候选只给方向、带「疑似」framing
        assert result.hypothesis
        assert all(any(f in text for f in ALLOWED_FRAMINGS) for text in result.hypothesis)

    @pytest.mark.parametrize("word", BANNED_WORDS)
    def test_every_banned_word_rejected(self, word):
        gateway = StubGateway([_hypo(f"疑似{word}风险")])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "template-fallback"
        assert result.rejected_candidates

    def test_banned_word_inside_next_checks_also_rejected(self):
        gateway = StubGateway([
            _hypo(DEV_HIGH_CANDIDATES[0], [101], checks=["建议核查是否违规使用"]),
        ])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "template-fallback"


# --------------------------------------------------------------------------
# 越界候选被拒
# --------------------------------------------------------------------------


class TestOutOfBounds:
    def test_out_of_set_candidate_rejected_not_stored(self):
        gateway = StubGateway([
            _hypo(DEV_HIGH_CANDIDATES[0], [101]),
            _hypo("疑似外部势力破坏"),  # 候选集外
        ])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "model"
        assert result.hypothesis == (DEV_HIGH_CANDIDATES[0],)
        assert "疑似外部势力破坏" not in result.hypothesis
        assert any("越出受限候选集" in text for text in result.rejected_candidates)

    def test_all_out_of_set_degrades_to_template(self):
        gateway = StubGateway([_hypo("候选集外原因甲"), _hypo("候选集外原因乙")])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "template-fallback"
        assert len(result.rejected_candidates) == 2
        assert result.hypothesis  # 模板兜底非空


# --------------------------------------------------------------------------
# 无证据候选不入库
# --------------------------------------------------------------------------


class TestEvidenceConstraint:
    def test_empty_source_rows_rejected(self):
        gateway = StubGateway([_hypo(DEV_HIGH_CANDIDATES[0], rows=[])])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "template-fallback"  # 无可用候选 → 模板兜底
        assert any("无证据行支撑" in text for text in result.rejected_candidates)

    def test_rows_outside_evidence_rejected(self):
        gateway = StubGateway([_hypo(DEV_HIGH_CANDIDATES[0], rows=[999])])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "template-fallback"
        assert any("无证据行支撑" in text for text in result.rejected_candidates)

    def test_cited_source_rows_all_within_evidence(self):
        gateway = StubGateway([
            _hypo(DEV_HIGH_CANDIDATES[0], [101, 777]),
            _hypo(DEV_HIGH_CANDIDATES[1], [888, 102]),
        ])
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "model"
        assert set(result.cited_source_rows) <= set(EVIDENCE_ROWS)
        assert set(result.cited_source_rows) == {101, 102}


# --------------------------------------------------------------------------
# 降级路径与上下文
# --------------------------------------------------------------------------


class TestFallbackAndContext:
    def test_gateway_none_uses_template(self):
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=None)
        assert result.mode == "template-fallback"
        assert result.hypothesis
        assert len(result.next_checks) == len(result.hypothesis)
        assert result.cited_source_rows == tuple(EVIDENCE_ROWS)

    @pytest.mark.parametrize("exc", [
        ModelUnavailable("模型服务超时（已重试 2 次仍不可用）"),
        ModelError("模型服务返回 401（4xx 不重试）"),
        SchemaValidationError("响应缺少必需键：hypotheses"),
    ])
    def test_gateway_errors_degrade_to_template(self, exc):
        gateway = StubGateway(exc=exc)
        result = attribute("deviation_high", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "template-fallback"
        assert result.hypothesis
        assert gateway.calls == 1  # 只调用一次，重试纪律在网关内

    def test_past_conclusion_goes_into_prompt(self):
        gateway = StubGateway([_hypo(DEV_HIGH_CANDIDATES[0], [101])])
        attribute(
            "deviation_high", "high", EVIDENCE_ROWS, gateway=gateway,
            past_conclusion="上期现场核查结论：疑似夜间空调常开（待动力科确认）",
        )
        assert len(gateway.prompts) == 1
        prompt = gateway.prompts[0]
        assert "疑似夜间空调常开（待动力科确认）" in prompt  # 往次结论作上下文
        for reason in DEV_HIGH_CANDIDATES:  # 受限候选集全量进 prompt
            assert reason in prompt
        assert "101" in prompt  # 证据行摘要进 prompt

    def test_constant_uses_template_without_model_call(self):
        """坏表挂账类形态：无归因候选集，直接模板（不调模型）。"""
        gateway = StubGateway([_hypo("任意")])
        result = attribute("constant", "high", EVIDENCE_ROWS, gateway=gateway)
        assert result.mode == "template-fallback"
        assert gateway.calls == 0
        assert result.hypothesis  # constant 模板非空
        assert all(any(f in text for f in ALLOWED_FRAMINGS) for text in result.hypothesis)

    def test_unknown_anomaly_type_falls_to_template(self):
        result = attribute("没见过的形态", "high", EVIDENCE_ROWS, gateway=None)
        assert result.mode == "template-fallback"
        assert result.hypothesis

    def test_no_banned_word_in_template_output(self):
        for anomaly_type, direction in [
            ("deviation_high", "high"), ("step_down", "low"),
            ("outlier_cluster", "high"), ("constant", "high"),
        ]:
            result = attribute(anomaly_type, direction, EVIDENCE_ROWS)
            for text in (*result.hypothesis,
                         *(c for checks in result.next_checks for c in checks)):
                assert not any(word in text for word in BANNED_WORDS)