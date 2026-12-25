# -*- coding: utf-8 -*-
"""Task 35 验收：核查单结构化生成（核心产物）。

四类断言 + 扩展：

1. **字段齐全**：generate_ticket 产出的 ticket.to_body() 字段集与
   spec.md「输出闭环」body 规范逐字段比对（17 字段集合相等、字段序一致；
   evidence_rows 每条五键；detector_plan 三键）；
2. **证据行可点回 source_row**：evidence_rows 与 verdict.evidence_rows
   逐条一致；window_start/window_end 缺省从证据行首末 ts 推导；
3. **措辞合规**：定性结论词（浪费/违规/…）命中即 ValueError（fail-fast，
   不静默过滤）；正常「疑似…」措辞通过；title 含方向中文（偏高/偏低）；
4. **detector_plan 三项齐全**：缺 contamination → ValueError；为 None →
   ValueError；三项齐 → to_body 可复核。

扩展：outcome 非 anomaly 拒出单；hypothesis >3 拒；next_checks 空拒；
derive_anomaly_type 六种映射；machine_preliminary=True 且证据行数一致。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from energy_detect.models import CN_TZ, EvidenceRow, Ticket, Verdict
from energy_detect.verdict.ticket import (
    BANNED_WORDS,
    MACHINE_PRELIMINARY_MARKER,
    SPEC_BODY_FIELDS,
    derive_anomaly_type,
    generate_ticket,
)

#: spec.md「输出闭环」body 规范的 17 字段（序即规范行序）
SPEC_FIELDS = {
    "title",
    "building_code",
    "dept_code",
    "meter_id",
    "period",
    "energy_type",
    "window_start",
    "window_end",
    "dev_ratio",
    "direction",
    "anomaly_type",
    "hypothesis",
    "next_checks",
    "evidence_rows",
    "detector_plan",
    "reported_by",
    "reported_at",
}

EVIDENCE_ROW_KEYS = {"ts", "value", "baseline", "z", "source_row"}
DETECTOR_PLAN_KEYS = {"detector_name", "contamination", "source"}

HYPOTHESIS = ("疑似夜间空调启停变化",)
NEXT_CHECKS = ("查该楼层夜间空调启停记录", "核对同楼栋其他表计是否同步偏高")


def _evidence_rows() -> tuple[EvidenceRow, ...]:
    """三条证据行：ts 跨 2026-10-29 ~ 2026-10-31，source_row 14/15/16。"""
    return (
        EvidenceRow(datetime(2026, 10, 29, 8, 0, tzinfo=CN_TZ), 7300.0, 5100.0, 2.1, 14),
        EvidenceRow(datetime(2026, 10, 30, 8, 0, tzinfo=CN_TZ), 7400.0, 5100.0, 2.2, 15),
        EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
    )


def _verdict(**overrides) -> Verdict:
    """异常候选判定 fixture（与 tests/test_itsm_client.py 同口径）。"""
    base: dict = {
        "meter_id": "E-M-201",
        "building_code": "门诊𬭸楼",
        "dept_code": "KF-01",
        "energy_type": "electric",
        "unit": "kWh",
        "period": "2026-10",
        "read_ts": datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ),
        "current_value": 7500.0,
        "baseline_mean": 5100.0,
        "baseline_periods": ("2026-08", "2026-09"),
        "dev_ratio": 0.471,
        "dev_pct": 47.1,
        "direction": "high",
        "threshold": 0.30,
        "detector_name": "spectral_residual",
        "source_row": 16,
        "outcome": "anomaly",
        "shape": "step",
        "evidence_rows": _evidence_rows(),
        "detector_plan": {
            "detector_name": "spectral_residual",
            "contamination": 0.1,
            "source": "kb_default",
        },
    }
    base.update(overrides)
    return Verdict(**base)


def _make(verdict: Verdict | None = None, **kwargs) -> Ticket:
    kwargs.setdefault("hypothesis", HYPOTHESIS)
    kwargs.setdefault("next_checks", NEXT_CHECKS)
    kwargs.setdefault("reported_by", "能源管理岗-张某")
    return generate_ticket(verdict or _verdict(), **kwargs)


# --------------------------------------------------------------- 1. 字段齐全
class TestBodyFieldCompleteness:
    def test_body_field_set_equals_spec_17(self):
        body = _make().to_body()
        assert len(SPEC_FIELDS) == 17
        assert set(body.keys()) == SPEC_FIELDS, (
            f"缺 {SPEC_FIELDS - set(body)}，多 {set(body) - SPEC_FIELDS}"
        )

    def test_body_field_order_matches_spec(self):
        body = _make().to_body()
        assert list(body.keys()) == list(SPEC_BODY_FIELDS)

    def test_evidence_rows_each_have_five_keys(self):
        body = _make().to_body()
        assert body["evidence_rows"], "证据行不得为空"
        for row in body["evidence_rows"]:
            assert set(row.keys()) == EVIDENCE_ROW_KEYS

    def test_detector_plan_has_exactly_three_keys(self):
        body = _make().to_body()
        assert set(body["detector_plan"].keys()) == DETECTOR_PLAN_KEYS

    def test_body_scalar_values_come_from_verdict(self):
        verdict = _verdict()
        body = _make(verdict).to_body()
        assert body["meter_id"] == "E-M-201"
        assert body["building_code"] == verdict.building_code
        assert body["dept_code"] == "KF-01"
        assert body["period"] == "2026-10"
        assert body["energy_type"] == "electric"
        assert body["dev_ratio"] == 0.471
        assert body["direction"] == "high"
        assert body["reported_by"] == "能源管理岗-张某"
        # hypothesis / next_checks 序列化为 list
        assert body["hypothesis"] == list(HYPOTHESIS)
        assert body["next_checks"] == list(NEXT_CHECKS)
        # reported_at 为带时区 ISO 字符串
        parsed = datetime.fromisoformat(body["reported_at"])
        assert parsed.tzinfo is not None

    def test_title_shape_meter_period_direction(self):
        ticket = _make()
        assert ticket.title == "E-M-201 2026-10 用电偏高核查"


# --------------------------------------------------- 2. 证据行可点回 source_row
class TestEvidenceRowsClickable:
    def test_source_rows_match_verdict_row_by_row(self):
        verdict = _verdict()
        ticket = _make(verdict)
        assert len(ticket.evidence_rows) == len(verdict.evidence_rows)
        for got, src in zip(ticket.evidence_rows, verdict.evidence_rows):
            assert got == src  # frozen dataclass 逐字段相等
            assert got.source_row == src.source_row

    def test_body_source_rows_clickable_back(self):
        body = _make().to_body()
        assert [r["source_row"] for r in body["evidence_rows"]] == [14, 15, 16]
        assert body["evidence_rows"][-1]["ts"] == datetime(
            2026, 10, 31, 8, 0, tzinfo=CN_TZ
        ).isoformat()

    def test_window_defaults_from_first_last_evidence_ts(self):
        ticket = _make()  # window_start / window_end 缺省
        assert ticket.window_start == "2026-10-29"  # 首行 ts 的日期
        assert ticket.window_end == "2026-10-31"    # 末行 ts 的日期

    def test_explicit_window_overrides_default(self):
        ticket = _make(window_start="2026-10-01", window_end="2026-10-31")
        assert ticket.window_start == "2026-10-01"
        assert ticket.window_end == "2026-10-31"

    def test_missing_evidence_rows_rejected(self):
        with pytest.raises(ValueError, match="证据行"):
            _make(_verdict(evidence_rows=()))


# --------------------------------------------------------------- 3. 措辞合规
class TestWordingCompliance:
    @pytest.mark.parametrize("word", BANNED_WORDS)
    def test_banned_word_in_hypothesis_raises(self, word):
        with pytest.raises(ValueError, match=word):
            _make(hypothesis=(f"疑似{word}导致用电上升",))

    def test_hypothesis_with_weifu_raises(self):
        with pytest.raises(ValueError, match="浪费"):
            _make(hypothesis=("疑似空调浪费",))

    def test_hypothesis_with_weigui_raises(self):
        with pytest.raises(ValueError, match="违规"):
            _make(hypothesis=("违规用能嫌疑",))

    def test_banned_word_in_next_checks_raises(self):
        with pytest.raises(ValueError, match="偷用"):
            _make(next_checks=("查是否偷用",))

    def test_banned_word_in_title_raises(self):
        # title 由 meter_id/period/方向中文拼装：实体字段带禁令词同样 fail-fast
        with pytest.raises(ValueError, match="盗用"):
            _make(_verdict(meter_id="E-盗用-201"))

    def test_normal_suspected_wording_passes(self):
        ticket = _make(hypothesis=("疑似夜间空调启停变化",))
        assert ticket.hypothesis == ("疑似夜间空调启停变化",)
        assert "疑似" in ticket.hypothesis[0]

    def test_title_contains_direction_chinese_high(self):
        ticket = _make(_verdict(direction="high", shape="step"))
        assert "偏高" in ticket.title
        assert ticket.title == "E-M-201 2026-10 用电偏高核查"

    def test_title_contains_direction_chinese_low(self):
        ticket = _make(_verdict(direction="low", shape="step"))
        assert "偏低" in ticket.title
        assert ticket.title == "E-M-201 2026-10 用电偏低核查"

    def test_empty_hypothesis_item_rejected(self):
        with pytest.raises(ValueError):
            _make(hypothesis=("疑似空调启停变化", ""))


# --------------------------------------------------- 4. detector_plan 三项齐全
class TestDetectorPlanTraceability:
    def test_missing_contamination_raises(self):
        verdict = _verdict(
            detector_plan={"detector_name": "spectral_residual", "source": "kb_default"}
        )
        with pytest.raises(ValueError, match="contamination"):
            _make(verdict)

    def test_missing_detector_name_raises(self):
        verdict = _verdict(
            detector_plan={"contamination": 0.1, "source": "kb_default"}
        )
        with pytest.raises(ValueError, match="detector_name"):
            _make(verdict)

    def test_missing_source_raises(self):
        verdict = _verdict(
            detector_plan={"detector_name": "iforest", "contamination": 0.1}
        )
        with pytest.raises(ValueError, match="source"):
            _make(verdict)

    def test_none_detector_plan_raises(self):
        verdict = _verdict(detector_plan=None)
        with pytest.raises(ValueError, match="判定缺少 detector_plan 留痕"):
            _make(verdict)

    def test_complete_plan_reviewable_in_body(self):
        # 完整 DetectionPlan.to_dict()（含额外留痕键）也可：body 收窄为三项
        verdict = _verdict(
            detector_plan={
                "detector_name": "iforest",
                "contamination": 0.08,
                "source": "priority-axis",
                "priority": "balanced",
                "routing_mode": "rule",
            }
        )
        body = _make(verdict).to_body()
        assert body["detector_plan"] == {
            "detector_name": "iforest",
            "contamination": 0.08,
            "source": "priority-axis",
        }


# ------------------------------------------------------------------- 扩展断言
class TestExtensions:
    @pytest.mark.parametrize("outcome", ["abstained", "known_fault", "normal"])
    def test_non_anomaly_outcome_rejected(self, outcome):
        with pytest.raises(ValueError, match="anomaly"):
            _make(_verdict(outcome=outcome))

    def test_four_hypotheses_rejected(self):
        with pytest.raises(ValueError, match="3"):
            _make(hypothesis=("候选一", "候选二", "候选三", "候选四"))

    def test_three_hypotheses_allowed(self):
        ticket = _make(hypothesis=("候选一", "候选二", "候选三"))
        assert len(ticket.hypothesis) == 3

    def test_next_checks_may_exceed_hypothesis(self):
        # next_checks 是逐条取证动作清单，可多于 hypothesis（数量不一致允许）
        ticket = _make(
            hypothesis=("疑似夜间空调启停变化",),
            next_checks=("查夜间空调启停记录", "核对同楼栋表计", "现场抽查机房"),
        )
        assert len(ticket.hypothesis) == 1
        assert len(ticket.next_checks) == 3

    def test_empty_next_checks_rejected(self):
        with pytest.raises(ValueError, match="next_checks"):
            _make(next_checks=())

    def test_derive_anomaly_type_six_mappings(self):
        assert derive_anomaly_type("step", "high") == "step_up"
        assert derive_anomaly_type("step", "low") == "step_down"
        assert derive_anomaly_type("drift", "high") == "drift"
        assert derive_anomaly_type("spike", "low") == "spike"
        assert derive_anomaly_type("outlier_cluster", "high") == "outlier_cluster"
        assert derive_anomaly_type("none", "high") == "deviation_high"

    def test_derive_anomaly_type_fallback_and_invalid_direction(self):
        assert derive_anomaly_type("", "low") == "deviation_low"
        assert derive_anomaly_type("deviation", "high") == "deviation_high"
        # 「按 direction」取值非法时显式报错，不猜
        with pytest.raises(ValueError):
            derive_anomaly_type("none", "up")
        with pytest.raises(ValueError):
            derive_anomaly_type("step", "")

    def test_machine_preliminary_and_evidence_count(self):
        verdict = _verdict()
        ticket = _make(verdict)
        assert ticket.machine_preliminary is True
        assert len(ticket.evidence_rows) == verdict.evidence_count == len(verdict.evidence_rows)
        assert MACHINE_PRELIMINARY_MARKER == "机器初判 · 待人工复核"

    def test_anomaly_type_derived_from_shape_and_direction(self):
        assert _make(_verdict(shape="step", direction="high")).anomaly_type == "step_up"
        assert _make(_verdict(shape="drift", direction="low")).anomaly_type == "drift"
        assert _make(_verdict(shape="none", direction="high")).anomaly_type == "deviation_high"

    def test_reported_at_defaults_to_cn_now(self):
        before = datetime.now(CN_TZ)
        ticket = _make()
        assert ticket.reported_at.tzinfo is not None
        assert ticket.reported_at >= before.replace(microsecond=0)

    def test_water_and_steam_title_labels(self):
        water = _make(_verdict(energy_type="water", unit="m3", direction="low"))
        assert water.title == "E-M-201 2026-10 用水偏低核查"
        steam = _make(_verdict(energy_type="steam", unit="t"))
        assert steam.title == "E-M-201 2026-10 用汽偏高核查"
