"""Task 12 验收：7 态状态机（合法迁移 / 非法拒绝 / 自动白名单 / 审计留痕）。"""

from __future__ import annotations

import pytest

from energy_detect.closure.state import (
    OUTCOME_TO_STATE,
    TRANSITION_TABLE,
    VERDICT_CREATABLE_STATES,
    IllegalTransitionError,
    StateMachine,
    StateMachineError,
    VerdictState,
)
from energy_detect.ledger import Ledger


@pytest.fixture()
def sm():
    return StateMachine()


@pytest.fixture()
def sm_ledger(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite3")
    ledger.migrate()
    return StateMachine(ledger=ledger), ledger


class TestLegalTransitions:
    def test_main_chain(self, sm):
        # 常态 → 待核查（系统自动）→ 已派单（人工）→ 已核查（ITSM）→ 已结案（ITSM）
        s = sm.transition(VerdictState.NORMAL, VerdictState.PENDING_REVIEW, "system")
        assert s == VerdictState.PENDING_REVIEW
        s = sm.transition(s, VerdictState.DISPATCHED, "confirm:张某")
        assert s == VerdictState.DISPATCHED
        s = sm.transition(s, VerdictState.INSPECTED, "itsm:WO-2026-0042")
        assert s == VerdictState.INSPECTED
        s = sm.transition(s, VerdictState.CLOSED, "itsm:WO-2026-0042")
        assert s == VerdictState.CLOSED

    def test_branch_false_positive(self, sm):
        s = sm.transition(VerdictState.PENDING_REVIEW, VerdictState.FALSE_POSITIVE, "confirm:李某")
        assert s == VerdictState.FALSE_POSITIVE

    def test_branch_known_fault(self, sm):
        s = sm.transition(VerdictState.PENDING_REVIEW, VerdictState.KNOWN_FAULT, "confirm:李某")
        assert s == VerdictState.KNOWN_FAULT

    def test_withdraw_dispatched_to_pending(self, sm):
        s = sm.transition(VerdictState.DISPATCHED, VerdictState.PENDING_REVIEW, "confirm:张某")
        assert s == VerdictState.PENDING_REVIEW

    def test_verdict_create_four_states(self, sm):
        for outcome, expected in OUTCOME_TO_STATE.items():
            assert sm.create_from_verdict(outcome, meter_id="E-M-201", period="2026-10") == expected

    def test_verdict_create_rejects_unknown_outcome(self, sm):
        with pytest.raises(StateMachineError):
            sm.create_from_verdict("maybe")

    def test_creatable_states_match_table(self):
        assert VERDICT_CREATABLE_STATES == {
            VerdictState.NORMAL, VerdictState.PENDING_REVIEW,
            VerdictState.KNOWN_FAULT, VerdictState.ABSTAINED,
        }


class TestIllegalTransitions:
    @pytest.mark.parametrize(
        "current,target,actor",
        [
            # 跳过中间态
            (VerdictState.PENDING_REVIEW, VerdictState.CLOSED, "confirm:张某"),
            (VerdictState.NORMAL, VerdictState.DISPATCHED, "confirm:张某"),
            #  backward：已结案改回待核查（最伤信任的故障）
            (VerdictState.CLOSED, VerdictState.PENDING_REVIEW, "confirm:张某"),
            (VerdictState.CLOSED, VerdictState.NORMAL, "system"),
            # 终态不允许迁出
            (VerdictState.KNOWN_FAULT, VerdictState.PENDING_REVIEW, "confirm:张某"),
            (VerdictState.FALSE_POSITIVE, VerdictState.PENDING_REVIEW, "confirm:张某"),
            (VerdictState.ABSTAINED, VerdictState.PENDING_REVIEW, "system"),
            (VerdictState.INSPECTED, VerdictState.PENDING_REVIEW, "confirm:张某"),
            # 系统不得自行派单
            (VerdictState.PENDING_REVIEW, VerdictState.DISPATCHED, "system"),
            # 未知 actor 前缀
            (VerdictState.NORMAL, VerdictState.PENDING_REVIEW, "robot"),
            ("not_a_state", VerdictState.PENDING_REVIEW, "system"),
        ],
    )
    def test_rejected(self, sm, current, target, actor):
        with pytest.raises(IllegalTransitionError):
            sm.transition(current, target, actor)

    def test_error_carries_codes_and_reason(self, sm):
        with pytest.raises(IllegalTransitionError) as exc_info:
            sm.transition(VerdictState.CLOSED, VerdictState.PENDING_REVIEW, "confirm:张某")
        assert exc_info.value.error_code == "STATE_ILLEGAL_TRANSITION"
        assert "已结案" in str(exc_info.value)
        assert "待核查" in str(exc_info.value)

    def test_can_transition_pure_check(self, sm):
        assert sm.can_transition(VerdictState.NORMAL, VerdictState.PENDING_REVIEW, "system")
        assert not sm.can_transition(VerdictState.CLOSED, VerdictState.NORMAL, "system")
        assert not sm.can_transition(VerdictState.PENDING_REVIEW, VerdictState.DISPATCHED, "system")


class TestAutoAdvanceWhitelist:
    def test_system_only_auto_writes_normal_to_pending(self):
        # 迁移表中 actor 含 'system' 的组合有且仅有 常态→待核查
        system_pairs = [
            (from_s, to_s)
            for from_s, targets in TRANSITION_TABLE.items()
            for to_s, prefixes in targets.items()
            if "system" in prefixes
        ]
        assert system_pairs == [(VerdictState.NORMAL, VerdictState.PENDING_REVIEW)]

    def test_confirm_required_for_dispatch(self):
        # 待核查→已派单 只接受 confirm（人工确认闸门，id 36）
        prefixes = TRANSITION_TABLE[VerdictState.PENDING_REVIEW][VerdictState.DISPATCHED]
        assert prefixes == frozenset({"confirm"})

    def test_itsm_required_for_receipt_driven(self):
        # 已核查/已结案 只接受 itsm 回执驱动（id 39：人先在 ITSM 内完成）
        assert TRANSITION_TABLE[VerdictState.DISPATCHED][VerdictState.INSPECTED] == frozenset({"itsm"})
        assert TRANSITION_TABLE[VerdictState.INSPECTED][VerdictState.CLOSED] == frozenset({"itsm"})

    def test_terminal_states_have_no_outgoing(self):
        for state in (VerdictState.CLOSED, VerdictState.KNOWN_FAULT,
                      VerdictState.FALSE_POSITIVE, VerdictState.ABSTAINED):
            assert TRANSITION_TABLE[state] == {}


class TestAuditTrail:
    def test_applied_transition_audited(self, sm_ledger):
        sm, ledger = sm_ledger
        sm.transition(VerdictState.NORMAL, VerdictState.PENDING_REVIEW, "system",
                      meter_id="E-M-201", period="2026-10")
        records = ledger.query_audit(meter_id="E-M-201", period="2026-10",
                                     action="state_transition")
        assert len(records) == 1
        assert records[0].actor == "system"
        assert records[0].detail["from"] == "normal"
        assert records[0].detail["to"] == "pending_review"
        assert records[0].detail["applied"] is True
        assert records[0].reason == ""

    def test_rejected_transition_audited_with_reason(self, sm_ledger):
        sm, ledger = sm_ledger
        with pytest.raises(IllegalTransitionError):
            sm.transition(VerdictState.PENDING_REVIEW, VerdictState.CLOSED, "confirm:张某",
                          meter_id="W-201", period="2026-10")
        records = ledger.query_audit(meter_id="W-201", period="2026-10",
                                     action="state_transition")
        assert len(records) == 1
        assert records[0].detail["applied"] is False
        assert records[0].reason  # 被拒原因非空（谁/何时/从哪到哪/原因 齐备）
        assert "待核查" in records[0].reason or "已结案" in records[0].reason

    def test_verdict_create_audited(self, sm_ledger):
        sm, ledger = sm_ledger
        sm.create_from_verdict("anomaly", meter_id="E-M-203", period="2026-10")
        records = ledger.query_audit(meter_id="E-M-203", action="verdict_create")
        assert len(records) == 1
        assert records[0].detail["state"] == "pending_review"

    def test_without_ledger_no_audit_no_error(self, sm):
        # 不注入 ledger 时只做校验（单测可无库跑）
        assert sm.transition(VerdictState.NORMAL, VerdictState.PENDING_REVIEW, "system") == \
            VerdictState.PENDING_REVIEW