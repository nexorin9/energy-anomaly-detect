"""Task 25（id 25）验收：降级路径（规则路由回落 + 固定归因模板 + 不自动派单）。

用假网关（抛 ModelUnavailable-超时 / ModelUnavailable-5xx / ModelError-4xx
三种桩）断言：

* 结果带 ``routing_mode='rule-fallback'`` / ``attribution_mode='template-fallback'``
  fallback 标记；
* 无外发请求（桩只被调用 1 次=仅模型调用本身，测试全程不起 HTTP 替身）；
* 状态不被推进（ticket / receipt 表零行，不产生派单调用）；
* 降级写审计（action ``model_fallback``，detail 含原 ``error_code``）+
  model_call ``fallback_used=1``；
* 正常路径（网关成功）不带 fallback 标记。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from energy_detect import ledger as led
from energy_detect.gateway.fallback import (
    ATTRIBUTION_MODE_FALLBACK,
    MARKER_TEXT,
    ROUTING_MODE_FALLBACK,
    attribute_with_fallback,
    plan_with_fallback,
    rule_fallback_plan,
    template_attribution,
)
from energy_detect.gateway.model_gateway import ModelError, ModelUnavailable
from energy_detect.models import CN_TZ, EvidenceRow

PROMPT = "请为这块表计选择检测器"

CANDIDATES = [
    {"detector_name": "ECOD", "contamination": 0.05},
    {"detector_name": "IForest", "contamination": 0.1},
    {"detector_name": "KShape", "contamination": 0.1},
]

ALL_ANOMALY_TYPES = (
    "deviation_high", "deviation_low", "step_up", "drift", "spike",
    "outlier_cluster", "constant", "zero_rate", "jump",
    "multiplier_mismatch", "meter_change_step",
)


class FakeGateway:
    """假网关桩：记录调用次数，按桩抛错或返回成功结果。"""

    model = "fake-model"
    base_url_host = "fake.invalid"

    def __init__(self, exc: Exception | None = None, result: dict[str, Any] | None = None):
        self.exc = exc
        self.result = result if result is not None else {}
        self.calls = 0
        self.prompts: list[str] = []

    def complete_json(self, prompt: str, schema: dict, *, purpose: str = "") -> dict:
        self.calls += 1
        self.prompts.append(prompt)
        if self.exc is not None:
            raise self.exc
        return dict(self.result)

    def complete(self, prompt: str, *, purpose: str = "") -> str:
        raise AssertionError("降级路径只应调用 complete_json")


@pytest.fixture()
def ledger(tmp_path: Path) -> led.Ledger:
    lg = led.Ledger(tmp_path / "ledger.sqlite3")
    lg.connect()
    lg.migrate()
    return lg


def _db_counts(ledger: led.Ledger) -> dict[str, int]:
    conn = ledger.connect()
    return {
        table: int(conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
        for table in ("ticket", "receipt", "verdict")
    }


def _fallback_audits(ledger: led.Ledger) -> list:
    return ledger.query_audit(action="model_fallback")


def _model_calls(ledger: led.Ledger) -> list[dict]:
    conn = ledger.connect()
    return [dict(row) for row in conn.execute("SELECT * FROM model_call").fetchall()]


# --------------------------------------------------------------------------
# 选型回落：规则路由（KB 默认序）
# --------------------------------------------------------------------------


class TestRuleFallbackPlan:
    def test_default_order_picks_first_candidate(self):
        plan = rule_fallback_plan(CANDIDATES)
        assert plan["detector_name"] == "ECOD"  # 列表序即 KB 默认序
        assert plan["contamination"] == 0.05
        assert plan["source"] == "kb_default"
        assert plan["routing_mode"] == ROUTING_MODE_FALLBACK
        assert plan["machine_preliminary"] is True
        assert plan["dispatchable"] is False  # 降级结果不得触发派单
        assert plan["marker"] == MARKER_TEXT

    def test_kb_rank_order_wins(self):
        candidates = [
            {"detector_name": "KShape", "contamination": 0.1, "kb_rank": 3},
            {"detector_name": "IForest", "contamination": 0.2, "kb_rank": 1},
            {"detector_name": "ECOD", "contamination": 0.05, "kb_rank": 2},
        ]
        assert rule_fallback_plan(candidates)["detector_name"] == "IForest"

    def test_disabled_candidates_skipped(self):
        candidates = [
            {"detector_name": "ECOD", "contamination": 0.05, "enabled": False},
            {"detector_name": "IForest", "contamination": 0.1},
        ]
        assert rule_fallback_plan(candidates)["detector_name"] == "IForest"

    def test_missing_contamination_uses_kb_default(self):
        plan = rule_fallback_plan([{"detector_name": "ECOD"}])
        assert plan["contamination"] == 0.1

    def test_empty_candidates_raise_explicit(self):
        with pytest.raises(ValueError):
            rule_fallback_plan([])

    def test_all_disabled_raise_explicit(self):
        with pytest.raises(ValueError):
            rule_fallback_plan([{"detector_name": "ECOD", "enabled": False}])


# --------------------------------------------------------------------------
# 归因回落：固定模板表
# --------------------------------------------------------------------------


class TestTemplateAttribution:
    @pytest.mark.parametrize("anomaly_type", ALL_ANOMALY_TYPES)
    @pytest.mark.parametrize("direction", ("high", "low"))
    def test_every_anomaly_type_covered(self, anomaly_type, direction):
        result = template_attribution(anomaly_type, direction)
        assert result["attribution_mode"] == ATTRIBUTION_MODE_FALLBACK
        assert result["dispatchable"] is False
        assert result["machine_preliminary"] is True
        assert result["conclusion"] == MARKER_TEXT  # 只给候选方向，不给定性结论
        assert result["candidate_causes"]  # 非空
        assert result["next_checks"]  # 非空
        assert all("疑似" in cause for cause in result["candidate_causes"])

    def test_unknown_anomaly_type_falls_to_generic(self):
        result = template_attribution("没见过的形态", "high")
        assert result["attribution_mode"] == ATTRIBUTION_MODE_FALLBACK
        assert result["dispatchable"] is False
        assert result["candidate_causes"]

    def test_evidence_summary_only_counts_and_range(self):
        rows = [
            EvidenceRow(datetime(2026, 10, 1, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7600.0, 5100.0, 2.5, 17),
        ]
        result = template_attribution("deviation_high", "high", rows)
        assert result["evidence_summary"]["count"] == 2
        assert "first_ts" in result["evidence_summary"]
        assert template_attribution("drift", "low")["evidence_summary"] == {"count": 0}


# --------------------------------------------------------------------------
# 编排：模型优先，失败即降级
# --------------------------------------------------------------------------

FAILURE_STUBS = [
    pytest.param(
        ModelUnavailable("模型服务超时（已重试 2 次仍不可用）"), "MODEL_UNAVAILABLE",
        id="timeout",
    ),
    pytest.param(
        ModelUnavailable("模型服务返回 503（已重试 2 次仍不可用）"), "MODEL_UNAVAILABLE",
        id="5xx",
    ),
    pytest.param(
        ModelError("模型服务返回 401（4xx 不重试）"), "MODEL_HTTP_ERROR",
        id="4xx",
    ),
]


class TestPlanWithFallback:
    def test_model_success_carries_no_fallback_marker(self, ledger):
        gateway = FakeGateway(result={"detector_name": "IForest", "contamination": 0.1})
        plan = plan_with_fallback(gateway, CANDIDATES, prompt=PROMPT, ledger=ledger)
        assert gateway.calls == 1
        assert plan["detector_name"] == "IForest"
        assert plan.get("routing_mode") != ROUTING_MODE_FALLBACK  # 正常路径不带 fallback 标记
        assert "dispatchable" not in plan  # 不可派单标记只属于降级输出
        assert _fallback_audits(ledger) == []  # 正常路径不写降级审计
        assert _model_calls(ledger) == []  # 假网关不落库；真网关由 id 9 自记

    def test_model_out_of_bounds_degrades(self, ledger):
        gateway = FakeGateway(result={"detector_name": "LSTMAD", "contamination": 0.1})
        plan = plan_with_fallback(gateway, CANDIDATES, prompt=PROMPT, ledger=ledger)
        assert plan["routing_mode"] == ROUTING_MODE_FALLBACK
        assert plan["detector_name"] == "ECOD"  # 越界即拒 → KB 默认序回落
        assert plan["error_code"] == "ROUTING_OUT_OF_BOUNDS"
        audits = _fallback_audits(ledger)
        assert len(audits) == 1
        assert audits[0].detail["error_code"] == "ROUTING_OUT_OF_BOUNDS"
        assert audits[0].detail["origin"] == "routing"

    @pytest.mark.parametrize(("exc", "expected_code"), FAILURE_STUBS)
    def test_gateway_failures_degrade_with_marker_and_audit(self, ledger, exc, expected_code):
        gateway = FakeGateway(exc=exc)
        plan = plan_with_fallback(gateway, CANDIDATES, prompt=PROMPT, ledger=ledger)

        # 结果带 fallback 标记 + 不可派单
        assert plan["routing_mode"] == ROUTING_MODE_FALLBACK
        assert plan["source"] == "kb_default"
        assert plan["dispatchable"] is False
        assert plan["machine_preliminary"] is True
        assert plan["marker"] == MARKER_TEXT

        # 无外发请求：桩只被调用 1 次（仅模型调用本身），测试全程无 HTTP 替身
        assert gateway.calls == 1

        # 状态不被推进：不产生派单调用（ticket / receipt / verdict 零行）
        assert _db_counts(ledger) == {"ticket": 0, "receipt": 0, "verdict": 0}

        # 降级写审计：action model_fallback，detail 含原 error_code
        audits = _fallback_audits(ledger)
        assert len(audits) == 1
        assert audits[0].detail["error_code"] == expected_code
        assert audits[0].detail["fallback_mode"] == ROUTING_MODE_FALLBACK

        # model_call 表 fallback_used=1 关联降级事件
        calls = _model_calls(ledger)
        assert len(calls) == 1
        assert calls[0]["fallback_used"] == 1
        assert calls[0]["error_code"] == expected_code


class TestAttributeWithFallback:
    def test_model_success_carries_no_fallback_marker(self, ledger):
        gateway = FakeGateway(result={
            "candidate_causes": ["疑似夜间空调启停变化"],
            "next_checks": ["查夜间空调启停记录"],
        })
        result = attribute_with_fallback(
            gateway, "deviation_high", "high", prompt=PROMPT, ledger=ledger
        )
        assert gateway.calls == 1
        assert result["attribution_mode"] == "model"
        assert result.get("attribution_mode") != ATTRIBUTION_MODE_FALLBACK
        assert "dispatchable" not in result
        assert _fallback_audits(ledger) == []

    @pytest.mark.parametrize(("exc", "expected_code"), FAILURE_STUBS)
    def test_gateway_failures_degrade_to_template(self, ledger, exc, expected_code):
        gateway = FakeGateway(exc=exc)
        result = attribute_with_fallback(
            gateway, "deviation_high", "high", prompt=PROMPT, ledger=ledger
        )
        assert result["attribution_mode"] == ATTRIBUTION_MODE_FALLBACK
        assert result["conclusion"] == MARKER_TEXT
        assert result["dispatchable"] is False
        assert gateway.calls == 1
        assert _db_counts(ledger) == {"ticket": 0, "receipt": 0, "verdict": 0}

        audits = _fallback_audits(ledger)
        assert len(audits) == 1
        assert audits[0].detail["error_code"] == expected_code
        assert audits[0].detail["origin"] == "attribution"
        assert audits[0].detail["fallback_mode"] == ATTRIBUTION_MODE_FALLBACK

        calls = _model_calls(ledger)
        assert len(calls) == 1
        assert calls[0]["fallback_used"] == 1