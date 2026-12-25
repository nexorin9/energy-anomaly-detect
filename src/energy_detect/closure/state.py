"""7 态状态机（Task 12）。

源产品完全无外发调用、是无业务状态的单次运行，本轮新建。状态迁移规则：

- 主链：常态 → 待核查 → 已派单 → 已核查 → 已结案；
- 旁支：已知异常（坏表挂账）/ 误报 / 不可判定；
- **系统只能自动写「常态 → 待核查」**；其余迁移全部由人工确认
  （id 36，actor=`confirm:工号`）或 ITSM 回执（id 39，actor=`itsm:单号`）驱动；
- 非法迁移一律拒绝并留审计（谁、何时、从哪到哪、被拒原因）——巡检班
  已经结案的工单被系统改回待核查，是这类系统最伤信任的故障。

判定落库（内核产出）时记录可直接创建在 {常态, 待核查, 已知异常, 不可判定}
四个状态之一（``create_from_verdict``）；创建之后的每次迁移都过迁移表校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from ..ledger import Ledger


class VerdictState(str, Enum):
    """判定记录的 8 个状态（7 态 + 不可判定）。"""

    NORMAL = "normal"                      # 常态
    PENDING_REVIEW = "pending_review"      # 待核查
    DISPATCHED = "dispatched"              # 已派单
    INSPECTED = "inspected"                # 已核查
    CLOSED = "closed"                      # 已结案
    KNOWN_FAULT = "known_fault"            # 已知异常（坏表挂账）
    FALSE_POSITIVE = "false_positive"      # 误报
    ABSTAINED = "abstained"                # 不可判定

    @property
    def label_zh(self) -> str:
        return STATE_LABELS_ZH[self]


#: 界面与台账用的中文名
STATE_LABELS_ZH: dict[VerdictState, str] = {
    VerdictState.NORMAL: "常态",
    VerdictState.PENDING_REVIEW: "待核查",
    VerdictState.DISPATCHED: "已派单",
    VerdictState.INSPECTED: "已核查",
    VerdictState.CLOSED: "已结案",
    VerdictState.KNOWN_FAULT: "已知异常·挂账",
    VerdictState.FALSE_POSITIVE: "误报",
    VerdictState.ABSTAINED: "不可判定",
}

#: actor 前缀：system（系统自动）/ confirm（人工确认）/ itsm（ITSM 回执）
ACTOR_PREFIXES = ("system", "confirm", "itsm")

#: 迁移表：from → {to: 允许的 actor 前缀}
#: 未列出的 (from, to) 组合一律非法。
TRANSITION_TABLE: dict[VerdictState, dict[VerdictState, frozenset[str]]] = {
    VerdictState.NORMAL: {
        # 系统自动推进的唯一白名单；人工也可触发（confirm 是 system 的超集）
        VerdictState.PENDING_REVIEW: frozenset({"system", "confirm"}),
    },
    VerdictState.PENDING_REVIEW: {
        # 派单必须人工确认（id 36 闸门）；驳回为误报也是人工动作
        VerdictState.DISPATCHED: frozenset({"confirm"}),
        VerdictState.FALSE_POSITIVE: frozenset({"confirm"}),
        VerdictState.KNOWN_FAULT: frozenset({"confirm"}),
        # 撤回（未实际外发前）回到待核查
        VerdictState.NORMAL: frozenset({"confirm"}),
    },
    VerdictState.DISPATCHED: {
        # 已核查由 ITSM 回执推进（id 39）；人工可撤回到待核查（未派单撤回）
        VerdictState.INSPECTED: frozenset({"itsm"}),
        VerdictState.PENDING_REVIEW: frozenset({"confirm"}),
    },
    VerdictState.INSPECTED: {
        # 已结案由 ITSM 回执推进（巡检班在 ITSM 内人工完成）
        VerdictState.CLOSED: frozenset({"itsm"}),
    },
    # 终态：已结案 / 已知异常挂账 / 误报 / 不可判定 不允许任何迁出
    VerdictState.CLOSED: {},
    VerdictState.KNOWN_FAULT: {},
    VerdictState.FALSE_POSITIVE: {},
    VerdictState.ABSTAINED: {},
}

#: 判定落库时允许直接创建的状态（内核产出四态 → 状态机）
VERDICT_CREATABLE_STATES = frozenset(
    {
        VerdictState.NORMAL,
        VerdictState.PENDING_REVIEW,
        VerdictState.KNOWN_FAULT,
        VerdictState.ABSTAINED,
    }
)

#: 内核 outcome（models.Verdict.outcome / 金标准 expected_verdict）→ 初始状态
OUTCOME_TO_STATE: dict[str, VerdictState] = {
    "normal": VerdictState.NORMAL,
    "anomaly": VerdictState.PENDING_REVIEW,
    "known_fault": VerdictState.KNOWN_FAULT,
    "abstained": VerdictState.ABSTAINED,
}


class StateMachineError(RuntimeError):
    """状态机错误基类。"""

    error_code = "STATE_MACHINE_ERROR"


class IllegalTransitionError(StateMachineError):
    """非法迁移：拒绝并留审计。"""

    error_code = "STATE_ILLEGAL_TRANSITION"


def _state_label(state: Any) -> str:
    """状态中文名（容忍非枚举输入用于报错文案）。"""
    if isinstance(state, VerdictState):
        return state.label_zh
    return str(state)


def _state_value(state: Any) -> str:
    """状态字面量（容忍非枚举输入用于审计 detail）。"""
    if isinstance(state, VerdictState):
        return state.value
    return str(state)


@dataclass(frozen=True)
class TransitionRecord:
    """一次迁移（含被拒）的审计载荷。"""

    actor: str
    from_state: VerdictState
    to_state: VerdictState | None
    applied: bool
    reason: str = ""
    detail: dict[str, Any] | None = None


class StateMachine:
    """状态机：迁移校验 + 审计留痕。

    ``ledger`` 注入时每次迁移（含被拒）写一条审计（action=
    ``state_transition``，detail 含 from/to/actor，被拒附 reason）；
    不注入则只做校验与返回（单测可无库跑）。
    """

    def __init__(self, ledger: Ledger | None = None) -> None:
        self._ledger = ledger

    # ------------------------------------------------------------------ 创建

    def create_from_verdict(self, outcome: str, meter_id: str = "", period: str = "") -> VerdictState:
        """判定落库：内核 outcome → 初始状态。非法 outcome 显式报错。"""
        state = OUTCOME_TO_STATE.get(outcome)
        if state is None:
            raise StateMachineError(
                f"未知判定 outcome：{outcome!r}（只接受 {sorted(OUTCOME_TO_STATE)}）"
            )
        if state not in VERDICT_CREATABLE_STATES:
            raise StateMachineError(
                f"状态 {state.value} 不允许由判定直接创建（需经迁移表进入）"
            )
        self._audit(
            actor="system",
            action="verdict_create",
            meter_id=meter_id,
            period=period,
            detail={"outcome": outcome, "state": state.value},
            reason="",
        )
        return state

    # ------------------------------------------------------------------ 迁移

    def can_transition(self, current: VerdictState, target: VerdictState, actor: str) -> bool:
        """校验迁移是否合法（不写审计）。"""
        return self._check(current, target, actor) is None

    def transition(
        self,
        current: VerdictState,
        target: VerdictState,
        actor: str,
        meter_id: str = "",
        period: str = "",
    ) -> VerdictState:
        """执行迁移：合法 → 返回目标状态并留审计；非法 → 抛
        :class:`IllegalTransitionError` 并留被拒审计（谁、何时、从哪到哪、
        被拒原因）。
        """
        rejection = self._check(current, target, actor)
        if rejection is not None:
            self._audit(
                actor=actor,
                action="state_transition",
                meter_id=meter_id,
                period=period,
                detail={"from": _state_value(current), "to": _state_value(target), "applied": False},
                reason=rejection,
            )
            raise IllegalTransitionError(
                f"非法迁移：{_state_label(current)} → {_state_label(target)}（actor={actor}）：{rejection}"
            )
        self._audit(
            actor=actor,
            action="state_transition",
            meter_id=meter_id,
            period=period,
            detail={"from": current.value, "to": target.value, "applied": True},
            reason="",
        )
        return target

    # ------------------------------------------------------------------ 内部

    def _check(self, current: VerdictState, target: VerdictState, actor: str) -> str | None:
        """返回 None=合法，否则为被拒原因。"""
        if not isinstance(current, VerdictState) or not isinstance(target, VerdictState):
            return "状态必须是 VerdictState 枚举"
        prefix = actor.split(":", 1)[0] if actor else ""
        if prefix not in ACTOR_PREFIXES:
            return f"actor 前缀 {prefix!r} 不在 {ACTOR_PREFIXES} 内"
        allowed_prefixes = TRANSITION_TABLE.get(current, {}).get(target)
        if allowed_prefixes is None:
            if target in TRANSITION_TABLE.get(current, {}):
                return "迁移目标存在但 actor 不被允许"
            return f"迁移表未允许 {current.label_zh} → {target.label_zh}"
        if prefix not in allowed_prefixes:
            return (
                f"{current.label_zh} → {target.label_zh} 只接受 actor 前缀 "
                f"{sorted(allowed_prefixes)}，实为 {prefix!r}"
            )
        return None

    def _audit(self, actor: str, action: str, meter_id: str, period: str,
               detail: dict[str, Any], reason: str) -> None:
        if self._ledger is None:
            return
        self._ledger.add_audit(
            actor=actor, action=action, meter_id=meter_id, period=period,
            detail=detail, reason=reason,
        )


__all__ = [
    "ACTOR_PREFIXES",
    "OUTCOME_TO_STATE",
    "STATE_LABELS_ZH",
    "TRANSITION_TABLE",
    "VERDICT_CREATABLE_STATES",
    "IllegalTransitionError",
    "StateMachine",
    "StateMachineError",
    "TransitionRecord",
    "VerdictState",
]