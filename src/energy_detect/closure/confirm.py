"""人工确认闸门（Task 36）。

本产品的责任边界在这一条落地：模型输出与机器判定只是待核查候选，
不得自行推进到「已派单」。确认前不得产生任何外发请求——这条要用
「零调用」断言守住，而不是靠代码 review。

- 确认接口：``confirm``（待核查 → 已派单）/ ``reject_as_false_positive``
  （待核查 → 误报），确认动作记录确认人与时间戳（审计）；
- 未确认的判定不进入待发队列；确认闸门在**客户端层拦截**
  （:class:`ConfirmedDispatcher` 是唯一外发路径），不依赖调用方自觉；
- 驳回为误报后状态进「误报」分支，误报记录进台账（供 id 31 的
  污染度回调使用）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..ledger import Ledger
from ..models import CN_TZ
from .state import StateMachine, VerdictState


class ConfirmGateError(RuntimeError):
    """确认闸门拦截：未经人工确认拒绝派单（确认前零外发调用）。"""

    error_code = "CONFIRM_GATE_REQUIRED"


@dataclass(frozen=True)
class Confirmation:
    """一次人工确认记录（确认人与时间戳齐备）。"""

    meter_id: str
    period: str
    operator: str
    action: str  # 'confirm' | 'reject'
    confirmed_at: datetime
    reason: str = ""


@dataclass(frozen=True)
class ConfirmResult:
    """确认动作结果。"""

    ok: bool
    state: VerdictState
    confirmation: Confirmation | None = None
    reason: str = ""


class ConfirmationGate:
    """人工确认闸门：状态机 + 台账 + 审计的编排。"""

    def __init__(self, ledger: Ledger, state_machine: StateMachine | None = None) -> None:
        self._ledger = ledger
        self._sm = state_machine or StateMachine(ledger=ledger)

    # ------------------------------------------------------------------ 确认

    def confirm(self, meter_id: str, period: str, operator: str) -> ConfirmResult:
        """人工确认：待核查 → 已派单。记录确认人与时间戳。"""
        operator = (operator or "").strip()
        if not operator:
            raise ConfirmGateError("确认必须带确认人（工号），不允许匿名确认")
        current = self._current_state(meter_id, period)
        new_state = self._sm.transition(
            current, VerdictState.DISPATCHED, f"confirm:{operator}", meter_id, period
        )
        self._ledger.set_verdict_state(meter_id, period, new_state.value)
        confirmed_at = datetime.now(CN_TZ)
        self._ledger.add_audit(
            actor=f"confirm:{operator}",
            action="human_confirm",
            meter_id=meter_id,
            period=period,
            detail={
                "action": "confirm",
                "operator": operator,
                "confirmed_at": confirmed_at.isoformat(),
                "state": new_state.value,
            },
            reason="",
        )
        return ConfirmResult(ok=True, state=new_state,
                             confirmation=Confirmation(meter_id, period, operator, "confirm", confirmed_at))

    def reject_as_false_positive(self, meter_id: str, period: str, operator: str,
                                 reason: str = "") -> ConfirmResult:
        """驳回为误报：待核查 → 误报；误报记录进台账（供 id 31 污染度回调）。"""
        operator = (operator or "").strip()
        if not operator:
            raise ConfirmGateError("驳回为误报必须带操作人（工号）")
        current = self._current_state(meter_id, period)
        new_state = self._sm.transition(
            current, VerdictState.FALSE_POSITIVE, f"confirm:{operator}", meter_id, period
        )
        self._ledger.set_verdict_state(meter_id, period, new_state.value)
        recorded_at = datetime.now(CN_TZ)
        self._ledger.add_audit(
            actor=f"confirm:{operator}",
            action="false_positive_record",
            meter_id=meter_id,
            period=period,
            detail={
                "operator": operator,
                "reason": reason,
                "recorded_at": recorded_at.isoformat(),
            },
            reason=reason,
        )
        return ConfirmResult(ok=True, state=new_state,
                             confirmation=Confirmation(meter_id, period, operator, "reject", recorded_at, reason),
                             reason=reason)

    # ------------------------------------------------------------------ 拦截

    def is_confirmed(self, meter_id: str, period: str) -> bool:
        """(meter_id, period) 是否已人工确认（存在 action=confirm 的确认审计）。

        驳回为误报（action=reject）**不算**确认——误报记录只供污染度回调。
        """
        records = self._ledger.query_audit(
            meter_id=meter_id, period=period, action="human_confirm"
        )
        return any(r.detail.get("action") == "confirm" for r in records)

    def guard_dispatch(self, meter_id: str, period: str) -> None:
        """客户端层拦截：未确认抛 :class:`ConfirmGateError`（确认前零外发）。"""
        if not self.is_confirmed(meter_id, period):
            raise ConfirmGateError(
                f"({meter_id}, {period}) 未经人工确认，拒绝派单——"
                f"模型输出与机器判定只是待核查候选，不得自行推进"
            )

    # ------------------------------------------------------------------ 内部

    def _current_state(self, meter_id: str, period: str) -> VerdictState:
        state = self._ledger.query_verdict_state(meter_id, period)
        if state is None:
            raise ConfirmGateError(f"({meter_id}, {period}) 无判定记录，无法确认")
        return VerdictState(state)


class ConfirmedDispatcher:
    """唯一外发路径：每次 send 必须先过确认闸门。

    包装底层外发客户端（ITSM 客户端，注入）；未确认时抛
    :class:`ConfirmGateError`，**底层客户端零调用**——闸门在客户端层
    拦截，不依赖调用方自觉。
    """

    def __init__(self, gate: ConfirmationGate, inner: Any) -> None:
        self._gate = gate
        self._inner = inner

    def send(self, ticket: Any) -> Any:
        self._gate.guard_dispatch(ticket.meter_id, ticket.period)
        return self._inner.send(ticket)


__all__ = [
    "ConfirmGateError",
    "Confirmation",
    "ConfirmationGate",
    "ConfirmResult",
    "ConfirmedDispatcher",
]