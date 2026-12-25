"""Task 38 验收：经验库回写 + 下轮同类异常自动带出上次结论。"""

from __future__ import annotations

from datetime import datetime

import pytest

from energy_detect.closure.experience import (
    conclusion_context,
    contamination_hint,
    record_conclusion,
    retrieve_conclusion,
)
from energy_detect.ledger import Ledger
from energy_detect.models import CN_TZ, PastConclusion


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(tmp_path / "exp.sqlite3")
    led.migrate()
    yield led
    led.close()


def _record(ledger, **overrides):
    kwargs = dict(
        meter_id="E-M-201",
        anomaly_type="deviation_high",
        window_start="2026-09-01",
        conclusion="确认为夜间空调常开，已整改",
        checked_by="巡检-李某",
        work_order_no="WO-2026-0007",
    )
    kwargs.update(overrides)
    return record_conclusion(ledger, **kwargs)


class TestWritebackAndRetrieve:
    def test_conclusion_retrieved_next_round(self, ledger):
        """结论回写后，下轮同类异常带出上次结论（带结论时间与核查人）。"""
        result = _record(ledger)
        assert result.inserted is True
        got = retrieve_conclusion(ledger, "E-M-201", anomaly_type="deviation_high")
        assert got is not None
        assert got.conclusion == "确认为夜间空调常开，已整改"
        assert got.checked_by == "巡检-李某"
        assert got.work_order_no == "WO-2026-0007"
        ctx = conclusion_context(got)
        assert "夜间空调常开" in ctx
        assert "巡检-李某" in ctx
        assert "WO-2026-0007" in ctx

    def test_no_conclusion_returns_none_no_error(self, ledger):
        """无往次结论时不报错（返回 None / 空串）。"""
        assert retrieve_conclusion(ledger, "E-M-999") is None
        assert conclusion_context(None) == ""
        assert contamination_hint(None) is None

    def test_anomaly_type_filter(self, ledger):
        _record(ledger, anomaly_type="deviation_high")
        assert retrieve_conclusion(ledger, "E-M-201", anomaly_type="spike") is None
        assert retrieve_conclusion(ledger, "E-M-201") is not None

    def test_upsert_same_business_key(self, ledger):
        """同业务键（meter_id+anomaly_type+window_start）重复回写 → 覆盖不重复。"""
        _record(ledger)
        second = _record(ledger, conclusion="复查：整改后仍偏高，建议查空调面板")
        assert second.inserted is False
        got = retrieve_conclusion(ledger, "E-M-201")
        assert got.conclusion == "复查：整改后仍偏高，建议查空调面板"

    def test_writeback_audited(self, ledger):
        _record(ledger)
        audits = ledger.query_audit(meter_id="E-M-201", action="experience_writeback")
        assert len(audits) == 1
        assert audits[0].detail["checked_by"] == "巡检-李某"
        assert audits[0].actor.startswith("experience:")

    def test_empty_conclusion_or_checker_rejected(self, ledger):
        with pytest.raises(ValueError):
            _record(ledger, conclusion="  ")
        with pytest.raises(ValueError):
            _record(ledger, checked_by="")


class TestContaminationHint:
    def test_false_positive_hint(self, ledger):
        _record(ledger, conclusion="核实为抄表错抄，属误报")
        assert contamination_hint(retrieve_conclusion(ledger, "E-M-201")) == "false_positive"

    def test_confirmed_hint(self, ledger):
        _record(ledger, conclusion="确认异常属实，夜间空调常开")
        assert contamination_hint(retrieve_conclusion(ledger, "E-M-201")) == "confirmed"

    def test_ambiguous_hint_none(self, ledger):
        _record(ledger, conclusion="已记录，待下轮观察")
        assert contamination_hint(retrieve_conclusion(ledger, "E-M-201")) is None

    def test_context_for_selection(self, ledger):
        """往次结论作为 id 8 选型上下文 / id 31 污染度回调输入。"""
        _record(ledger)
        got = retrieve_conclusion(ledger, "E-M-201")
        assert conclusion_context(got)  # 非空上下文
        assert contamination_hint(got) in ("confirmed", "false_positive", None)