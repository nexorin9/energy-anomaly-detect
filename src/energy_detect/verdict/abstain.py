"""拒判语义（Task 28）。

源产品只有 ``{0,1}`` 二值，没有第三态。本轮引入「不可判定」：四种拒判
原因必须互相区分（拒判率是验收指标之一，spec.md 要求 ≥5%），且拒判要
写清原因，不允许以「异常」冒充——把口径不明硬判成异常，正是这类工具
最常见的翻车方式。

四类拒判原因（与 tests/gold/gold_cases.jsonl 的 expected_abstain_reason
逐字一致）：

- ``baseline_insufficient`` 基线不足（R7）：有效历史期数 < 6；
- ``missing_rate_exceeded`` 缺失率超阈（R9）：缺失率 > 30%；
- ``caliber_ambiguous`` 口径不明（R2）：倍率不自洽，或能源平台读数与
  抄表读数相差 > 5%（两个权威源对不齐时，差异本身进人工队列）；
- ``entity_unbound`` 实体未绑定：编号缺失或一表多号（不猜不合并）。

拒判结果即三态语义中的第三态：既不进待核查队列，也不进坏表挂账，
只进「不可判定」清单并留审计（接线由 id 11 判定内核负责）。

**拒判不产生任何外发请求**：本模块是纯函数（无 I/O、不 import httpx /
closure / ledger），在外发链路上零调用由测试用打桩客户端守住。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 四类拒判原因（金标准词表，逐字一致）
ABSTAIN_REASONS = (
    "baseline_insufficient",
    "missing_rate_exceeded",
    "caliber_ambiguous",
    "entity_unbound",
)

#: 每类拒判原因对应的 spec 规则号
ABSTAIN_SPEC_RULES = {
    "baseline_insufficient": "R7",
    "missing_rate_exceeded": "R9",
    "caliber_ambiguous": "R2",
    "entity_unbound": "实体绑定（spec 闭环维度）",
}

#: 每类拒判原因的可读说明（界面与台账展示用）
ABSTAIN_EXPLANATIONS = {
    "baseline_insufficient": (
        "有效历史期数不足，无法建立该表计自身基线；"
        "待积累足够历史（≥6 期）后再判，不以「异常」冒充"
    ),
    "missing_rate_exceeded": (
        "采样点缺失率超过阈值（>30%），数据不足以支撑判定；"
        "请核对采集链路补数后重跑（R9 跳过本表）"
    ),
    "caliber_ambiguous": (
        "口径不明：倍率与表底差分不自洽，或能源平台读数与抄表读数相差超过 5%；"
        "两个权威源对不齐时差异本身进人工队列，不硬判（R2）"
    ),
    "entity_unbound": (
        "实体未绑定：表计编号缺失或一表多号，无法确认读数归属；"
        "不猜不合并，请信息科核对表计台账后重跑"
    ),
}


@dataclass(frozen=True)
class AbstainResult:
    """拒判判定结果（三态语义的第三态）。"""

    abstain: bool
    reason: str = ""
    explanation: str = ""
    spec_rule: str = ""

    def __post_init__(self) -> None:
        if self.abstain:
            if self.reason not in ABSTAIN_REASONS:
                raise ValueError(f"拒判原因必须在 {ABSTAIN_REASONS} 内，实为 {self.reason!r}")
            if not self.explanation:
                raise ValueError("拒判必须写清原因（explanation 非空）")
            if not self.spec_rule:
                raise ValueError("拒判必须带 spec 规则号（spec_rule 非空）")
        elif self.reason or self.explanation or self.spec_rule:
            raise ValueError("abstain=False 时 reason/explanation/spec_rule 必须为空")


def evaluate_abstain(
    *,
    history_periods: int,
    missing_rate: float,
    bound: bool,
    multiplier_ok: bool = True,
    platform_conflict: bool = False,
    min_periods: int = 6,
    missing_rate_max: float = 0.30,
) -> AbstainResult:
    """评估是否拒判。

    优先级（多因同时满足时按序取第一个）：
    ``entity_unbound`` → ``baseline_insufficient`` →
    ``missing_rate_exceeded`` → ``caliber_ambiguous``。

    都不满足 → ``abstain=False``（正常进入异常/正常判定）。
    """
    if not bound:
        return _abstain("entity_unbound")
    if history_periods < min_periods:
        return _abstain("baseline_insufficient")
    if missing_rate > missing_rate_max:
        return _abstain("missing_rate_exceeded")
    if not multiplier_ok or platform_conflict:
        return _abstain("caliber_ambiguous")
    return AbstainResult(abstain=False)


def _abstain(reason: str) -> AbstainResult:
    return AbstainResult(
        abstain=True,
        reason=reason,
        explanation=ABSTAIN_EXPLANATIONS[reason],
        spec_rule=ABSTAIN_SPEC_RULES[reason],
    )


def abstain_rate(results: list[AbstainResult]) -> float:
    """拒判率统计：拒判条数 / 总条数；空列表 → 0.0（不除零）。"""
    if not results:
        return 0.0
    return sum(1 for r in results if r.abstain) / len(results)


__all__ = [
    "ABSTAIN_EXPLANATIONS",
    "ABSTAIN_REASONS",
    "ABSTAIN_SPEC_RULES",
    "AbstainResult",
    "abstain_rate",
    "evaluate_abstain",
]