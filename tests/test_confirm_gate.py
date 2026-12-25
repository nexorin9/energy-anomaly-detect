"""Task 36 验收：人工确认闸门（未确认零外发 / 确认后恰好一次 / 误报留台账）。"""

from __future__ import annotations

from datetime import datetime

import pytest

from energy_detect.closure.confirm import (
    ConfirmGateError,
    ConfirmationGate,
    ConfirmedDispatcher,
)
from energy_detect.closure.state import IllegalTransitionError, VerdictState
from energy_detect.ledger import Ledger
from energy_detect.models import CN_TZ, EvidenceRow, Ticket, Verdict


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(tmp_path / "confirm.sqlite3")
    led.migrate()
    yield led
    led.close()


def _verdict(meter_id: str = "E-M-201", period: str = "2026-10",
             outcome: str = "anomaly") -> Verdict:
    return Verdict(
        meter_id=meter_id,
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        period=period,
        read_ts=datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ),
        current_value=7500.0,
        baseline_mean=5100.0,
        baseline_periods=("2026-08", "2026-09"),
        dev_ratio=0.471,
        dev_pct=47.1,
        direction="high",
        threshold=0.30,
        detector_name="spectral_residual",
        source_row=16,
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        outcome=outcome,
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
    )


def _ticket(meter_id: str = "E-M-201", period: str = "2026-10") -> Ticket:
    return Ticket(
        title=f"{meter_id} {period} 用电偏高核查",
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        meter_id=meter_id,
        period=period,
        energy_type="electric",
        window_start="2026-10-01",
        window_end="2026-10-31",
        dev_ratio=0.471,
        direction="high",
        anomaly_type="deviation_high",
        hypothesis=("疑似夜间空调启停变化",),
        next_checks=("查该楼层夜间空调启停记录",),
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
        reported_by="能源管理岗-张某",
        reported_at=datetime(2026, 11, 2, 9, 30, tzinfo=CN_TZ),
    )


class StubDispatcher:
    """打桩外发客户端：只计数，不发任何真实请求。"""

    def __init__(self) -> None:
        self.calls = 0
        self.last_ticket = None

    def send(self, ticket):
        self.calls += 1
        self.last_ticket = ticket
        return {"work_order_no": "WO-STUB-1"}


class TestZeroOutboundBeforeConfirm:
    def test_unconfirmed_dispatch_raises_and_stub_zero_calls(self, ledger):
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        stub = StubDispatcher()
        dispatcher = ConfirmedDispatcher(gate, stub)
        with pytest.raises(ConfirmGateError) as exc_info:
            dispatcher.send(_ticket())
        assert exc_info.value.error_code == "CONFIRM_GATE_REQUIRED"
        assert stub.calls == 0  # 确认前零外发调用

    def test_is_confirmed_false_before(self, ledger):
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        assert gate.is_confirmed("E-M-201", "2026-10") is False

    def test_confirm_nonexistent_record_rejected(self, ledger):
        gate = ConfirmationGate(ledger)
        with pytest.raises(ConfirmGateError):
            gate.confirm("E-M-999", "2026-10", "张某")

    def test_anonymous_confirm_rejected(self, ledger):
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        with pytest.raises(ConfirmGateError):
            gate.confirm("E-M-201", "2026-10", "  ")


class TestExactlyOneCallAfterConfirm:
    def test_confirmed_dispatch_calls_stub_once(self, ledger):
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        stub = StubDispatcher()
        dispatcher = ConfirmedDispatcher(gate, stub)

        result = gate.confirm("E-M-201", "2026-10", "张某")
        assert result.ok is True
        assert result.state == VerdictState.DISPATCHED
        assert gate.is_confirmed("E-M-201", "2026-10") is True

        dispatcher.send(_ticket())
        assert stub.calls == 1  # 确认后恰好 1 次外发调用
        assert stub.last_ticket.meter_id == "E-M-201"

    def test_confirmation_records_operator_and_timestamp(self, ledger):
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        result = gate.confirm("E-M-201", "2026-10", "张某")
        assert result.confirmation is not None
        assert result.confirmation.operator == "张某"
        assert result.confirmation.confirmed_at.tzinfo is not None

        audits = ledger.query_audit(meter_id="E-M-201", period="2026-10", action="human_confirm")
        assert len(audits) == 1
        assert audits[0].detail["operator"] == "张某"
        assert audits[0].detail["confirmed_at"]
        assert audits[0].actor == "confirm:张某"

    def test_double_confirm_rejected_by_state_machine(self, ledger):
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        gate.confirm("E-M-201", "2026-10", "张某")
        with pytest.raises(IllegalTransitionError):
            gate.confirm("E-M-201", "2026-10", "张某")  # 已派单不能再确认


class TestRejectAsFalsePositive:
    def test_reject_moves_state_and_records_ledger(self, ledger):
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        stub = StubDispatcher()
        dispatcher = ConfirmedDispatcher(gate, stub)

        result = gate.reject_as_false_positive("E-M-201", "2026-10", "李某", reason="抄表错抄")
        assert result.state == VerdictState.FALSE_POSITIVE
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "false_positive"

        # 误报记录进台账（供 id 31 污染度回调使用）
        records = ledger.query_audit(meter_id="E-M-201", period="2026-10",
                                     action="false_positive_record")
        assert len(records) == 1
        assert records[0].detail["reason"] == "抄表错抄"
        assert records[0].detail["operator"] == "李某"

        # 驳回不算确认：外发仍被拦截（零调用）
        assert gate.is_confirmed("E-M-201", "2026-10") is False
        with pytest.raises(ConfirmGateError):
            dispatcher.send(_ticket())
        assert stub.calls == 0

    def test_reject_requires_operator(self, ledger):
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        with pytest.raises(ConfirmGateError):
            gate.reject_as_false_positive("E-M-201", "2026-10", "")


class TestGateOnNonPendingStates:
    def test_normal_state_verdict_not_in_pending_queue(self, ledger):
        """outcome=normal 的判定初始状态是常态，确认闸门拒绝（不在待核查）。"""
        ledger.save_verdict(_verdict(outcome="normal"))
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "normal"
        gate = ConfirmationGate(ledger)
        with pytest.raises(IllegalTransitionError):
            gate.confirm("E-M-201", "2026-10", "张某")  # 常态→已派单 非法

    def test_dispatched_not_in_pending_review_queue(self, ledger):
        """已派单的判定不再出现在待核查队列（query_pending_review 过滤 state）。"""
        ledger.save_verdict(_verdict())
        assert len(ledger.query_pending_review("2026-10")) == 1
        gate = ConfirmationGate(ledger)
        gate.confirm("E-M-201", "2026-10", "张某")
        assert ledger.query_pending_review("2026-10") == []