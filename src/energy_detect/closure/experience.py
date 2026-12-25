"""经验库回写 + 往次结论带出（Task 38）。

闭环的最后一公里：巡检结论回写后，下一轮同类异常必须自动带出上次结论——
这是本产品相对「一次性告警」的核心差别，也是本轮「跨月结论回流」这一
差异点的落地。

- ``record_conclusion``：巡检结论写入 ``past_conclusion`` 台账
  （meter_id / anomaly_type / window_start / conclusion / checked_by /
  checked_at / work_order_no），业务键 upsert + 审计留痕；
- ``retrieve_conclusion``：在判定结果与核查单详情里带出同表计同形态的
  最近一次往次结论（带结论时间与核查人），供能源岗判断「是不是上次
  那个问题」；
- ``conclusion_context`` / ``contamination_hint``：往次结论同时作为
  id 31 的污染度回调输入与 id 8 的选型上下文。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..ledger import Ledger
from ..models import CN_TZ, PastConclusion

#: 误报/确认关键词（污染度回调用；与 id 31 adjust_contamination 对齐）
_FALSE_POSITIVE_KEYWORDS = ("误报", "错抄", "漏报", "不构成异常")
_CONFIRMED_KEYWORDS = ("确认异常", "属实", "已整改", "确认")


@dataclass(frozen=True)
class ConclusionRecorded:
    """一次经验库回写的结果。"""

    conclusion: PastConclusion
    inserted: bool  # True=新插入，False=覆盖更新（同业务键）
    audit_id: int = 0


def record_conclusion(
    ledger: Ledger,
    *,
    meter_id: str,
    anomaly_type: str,
    window_start: str,
    conclusion: str,
    checked_by: str,
    work_order_no: str = "",
    checked_at: datetime | None = None,
) -> ConclusionRecorded:
    """巡检结论写入 past_conclusion 台账（业务键 upsert + 审计）。

    ``conclusion`` 为巡检班在 ITSM 内完成的核查结论文本；``checked_by``
    为核查人。回写动作本身留审计（action=``experience_writeback``），
    满足「误报也留记录」「确认回写可追溯」的安全审计维度。
    """
    if not conclusion or not conclusion.strip():
        raise ValueError("往次结论不能为空（空结论不入库）")
    if not checked_by or not checked_by.strip():
        raise ValueError("回写往次结论必须带核查人（checked_by）")
    record = PastConclusion(
        meter_id=meter_id,
        anomaly_type=anomaly_type,
        window_start=window_start,
        conclusion=conclusion.strip(),
        checked_by=checked_by.strip(),
        checked_at=checked_at or datetime.now(CN_TZ),
        work_order_no=work_order_no,
    )
    inserted = ledger.upsert_past_conclusion(record)
    audit_id = ledger.add_audit(
        actor=f"experience:{record.checked_by}",
        action="experience_writeback",
        meter_id=meter_id,
        period=record.window_start[:7] if len(record.window_start) >= 7 else "",
        detail={
            "anomaly_type": anomaly_type,
            "window_start": window_start,
            "conclusion": record.conclusion,
            "checked_by": record.checked_by,
            "work_order_no": work_order_no,
            "inserted": inserted,
        },
        reason="",
    )
    return ConclusionRecorded(conclusion=record, inserted=inserted, audit_id=audit_id)


def retrieve_conclusion(
    ledger: Ledger, meter_id: str, anomaly_type: str | None = None
) -> PastConclusion | None:
    """带出同表计同形态的最近一次往次结论；无往次结论时返回 None（不报错）。

    判定结果与核查单详情消费本函数：能源岗据此判断「是不是上次那个问题」。
    """
    return ledger.latest_conclusion(meter_id, anomaly_type=anomaly_type)


def conclusion_context(conclusion: PastConclusion | None) -> str:
    """往次结论 → 选型/归因上下文文本（id 8 的 constraints 上下文消费）。

    无往次结论时返回空串（不伪造上下文）。
    """
    if conclusion is None:
        return ""
    return (
        f"上次核查结论（{conclusion.checked_at.strftime('%Y-%m-%d')}，"
        f"核查人 {conclusion.checked_by}"
        f"{'，工单 ' + conclusion.work_order_no if conclusion.work_order_no else ''}）："
        f"{conclusion.conclusion}"
    )


def contamination_hint(conclusion: PastConclusion | None) -> str | None:
    """往次结论 → 污染度回调提示（id 31 adjust_contamination 输入）。

    - 结论含误报关键词 → ``'false_positive'``（回调应降污染度）；
    - 含确认关键词 → ``'confirmed'``（回调可维持或微升）；
    - 无往次结论或语义不明 → ``None``（不回调）。
    """
    if conclusion is None:
        return None
    text = conclusion.conclusion
    if any(kw in text for kw in _FALSE_POSITIVE_KEYWORDS):
        return "false_positive"
    if any(kw in text for kw in _CONFIRMED_KEYWORDS):
        return "confirmed"
    return None


__all__ = [
    "ConclusionRecorded",
    "conclusion_context",
    "contamination_hint",
    "record_conclusion",
    "retrieve_conclusion",
]