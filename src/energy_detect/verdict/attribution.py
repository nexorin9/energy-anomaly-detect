"""领域归因翻译（id 30）：≤3 类候选原因 + 逐条 next_checks。

源产品这一层只做英文关键词的阈值调参建议
（``github_ref/pyod/pyod/utils/ad_engine.py:892 suggest_next_step``，只读
语义参照，产品代码不 import），不产出业务归因。本轮新建领域归因通道：
把「窗口 z 分 2.4、方向偏高」翻译成「优先查该楼层夜间空调启停记录」这类
院内可核对的候选方向 + 取证动作。

纪律（spec.md「AI 边界（ai_role = core）」+ 规则表 R8）：

* **受限候选集**：候选原因按 ``anomaly_type × direction`` 在
  :data:`CANDIDATE_REASONS` 划定（每类 ≤5 个，经验推断、待动力科确认），
  模型只能在集合内挑，越界候选拒绝并记 ``rejected_candidates``；
  坏表挂账类形态（constant / zero_rate / jump / multiplier_mismatch /
  meter_change_step）不出归因候选，直接走模板；
* **措辞约束**：输出禁止「浪费 / 违规 / 偷用 / 故障确诊 / 盗用 / 滥用」
  等定性词（:data:`BANNED_WORDS`），只允许「疑似 / 候选原因 / 建议核查 /
  可能」framing（:data:`ALLOWED_FRAMINGS`）；候选文本命中禁令 → 丢弃该
  候选并整体降级到模板；
* **证据约束**：每条候选必须引用至少一个证据行 ``source_row``
  （``cited_source_rows`` 可核对），无证据支撑的候选不入库；
* **上限**：≤ ``max_candidates``（默认 3）个候选，多余的拒绝并记录；
* **降级不静默**：``gateway=None`` 或模型抛
  ModelError / ModelUnavailable / SchemaValidationError →
  ``mode='template-fallback'``，用 ``gateway.fallback.template_attribution``
  的固定模板（只给候选方向，措辞「机器初判 · 待人工复核」由模板结论承载），
  返回 ``mode`` 标记；审计由判定内核（id 11）统一写，本模块保持纯函数
  （无 I/O、不写台账），与 ``verdict/abstain.py`` 同纪律。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from ..gateway.fallback import (
    ATTRIBUTION_MODE_FALLBACK,
    ATTRIBUTION_MODE_MODEL,
    template_attribution,
)
from ..gateway.model_gateway import ModelGatewayError

#: 定性词禁令：候选文本命中任一词 → 丢弃该候选并降级到模板
BANNED_WORDS: tuple[str, ...] = ("浪费", "违规", "偷用", "故障确诊", "盗用", "滥用")

#: 输出只允许的 framing 措辞（模板与模型候选都必须落在其一）
ALLOWED_FRAMINGS: tuple[str, ...] = ("疑似", "候选原因", "建议核查", "可能")

#: 模型归因响应的最小 schema（顶层 hypotheses 必填、必须是 list；
#: 条目形状 {"reason": str, "next_checks": [str], "source_rows": [int]}
#: 在 prompt 内显式约束，网关只做最小校验、不猜测填充）
ATTRIBUTION_HYPOTHESIS_SCHEMA: dict[str, Any] = {
    "required": ["hypotheses"],
    "properties": {"hypotheses": "list"},
}

#: 候选原因集：(anomaly_type, direction) → ≤5 个可选候选
#: （经验推断，待动力科确认；命名与 tests/gold/gold_cases.jsonl 词表一致：
#: anomaly_type ∈ deviation_high / deviation_low / step_up / step_down /
#: drift / spike / outlier_cluster）
#: constant / zero_rate / jump / multiplier_mismatch / meter_change_step
#: 走坏表挂账分支，**不出归因候选**（见 verdict/meter_fault.py 语义）。
CANDIDATE_REASONS: dict[tuple[str, str], tuple[str, ...]] = {
    ("deviation_high", "high"): (
        "夜间空调启停变化",
        "新增大功率设备未报备",
        "表计倍率或抄表口径变化",
        "楼层入住率上升",
        "管线损耗增加",
    ),
    ("deviation_low", "low"): (
        "区域停用或施工",
        "空调季末负荷下降",
        "表计故障少计",
        "抄表漏报",
        "租户退租",
    ),
    ("step_up", "high"): (
        "换表后倍率口径变化",
        "新增接入设备",
        "夜间常开设备",
        "抄表周期错位",
    ),
    ("step_down", "low"): (
        "设备退役",
        "区域改造停用",
        "表计低计",
        "口径调整",
    ),
    ("drift", "high"): (
        "季节性负荷爬升",
        "设备老化效率下降",
        "管线损耗渐变",
        "使用习惯变化",
    ),
    ("drift", "low"): (
        "季节性回落",
        "部分设备停用",
        "节能改造生效",
    ),
    ("spike", "high"): (
        "单点抄表错误",
        "瞬时大功率设备",
        "表计跳变",
    ),
    ("spike", "low"): (
        "抄表漏计",
        "瞬时停写",
    ),
    ("outlier_cluster", "high"): (
        "区域性事件（施工/活动）",
        "集群设备同启",
        "采集批量错抄",
    ),
    ("outlier_cluster", "low"): (
        "区域批量漏抄",
        "同停机组",
    ),
}

#: 逐条 next_checks 取证动作模板：候选原因 → 1-3 条可执行取证动作。
#: 模型未给 next_checks 时按此兜底；界面展示取证清单也用它。
NEXT_CHECKS: dict[str, tuple[str, ...]] = {
    "夜间空调启停变化": (
        "调取该楼层夜间（19:00–23:00）空调启停记录",
        "核对同期楼栋作息台账有无调整",
        "现场查看夜间空调面板设定与运行状态",
    ),
    "新增大功率设备未报备": (
        "核对设备台账与用电报备清单",
        "现场核查该楼层有无新增大功率设备",
        "比对设备接入工单时间线与异常窗时点",
    ),
    "表计倍率或抄表口径变化": (
        "核对换表台账（meter_change）倍率前后值",
        "复核 cum_value 差分 × 倍率与本期用量是否自洽（R2）",
        "与能源平台同期读数对账",
    ),
    "楼层入住率上升": (
        "核对科室在册人数变化记录",
        "对照同楼栋其他分项表计是否同步上升",
        "查看门禁 / 后勤工单系统的入住调整记录",
    ),
    "管线损耗增加": (
        "检查管线保温与跑冒滴漏巡检记录",
        "核对同期维修工单",
        "比对管段两端计量差值趋势",
    ),
    "区域停用或施工": (
        "核对停用 / 施工报批记录",
        "确认停用起止时间窗与异常窗是否吻合",
        "查看现场围挡与施工日志",
    ),
    "空调季末负荷下降": (
        "对照季节曲线确认是否为季末正常回落",
        "核对空调季结束时间台账",
        "比对去年同期同窗用量",
    ),
    "表计故障少计": (
        "现场核对表计显示值与采集值",
        "检查表计状态字段与坏表挂账记录",
        "比对同组表计走势是否同步偏低",
    ),
    "抄表漏报": (
        "回查抄表源行有无缺行",
        "核对抄表员交接班记录",
        "与能源平台读数对账补缺",
    ),
    "租户退租": (
        "核对租赁台账退租时间",
        "确认退租区域计量是否应拆分",
        "查看物业交接单",
    ),
    "换表后倍率口径变化": (
        "核对换表台账倍率前后值",
        "确认基线是否已按换表点分段（R1：换表阶跃不判用能异常）",
        "复核换表前后两段的差分口径",
    ),
    "新增接入设备": (
        "核对新装设备投运单",
        "比对设备接入时间点与阶跃时点",
        "现场核查设备铭牌功率与运行状态",
    ),
    "夜间常开设备": (
        "调取夜间时段分项读数确认常开特征",
        "核查常开设备清单（server / 培养箱 / 消毒等）",
        "现场查看设备运行状态与计划",
    ),
    "抄表周期错位": (
        "核对抄表起止日期与上期是否重叠",
        "比对窗口切分与楼栋作息表",
        "回查源行时间戳连续性",
    ),
    "设备退役": (
        "核对设备退役台账",
        "确认退役时间与阶跃时点是否吻合",
        "现场查看设备是否已拆除",
    ),
    "区域改造停用": (
        "核对改造立项与停水 / 停电通知",
        "确认改造范围与计量分区对应关系",
        "查看改造验收记录",
    ),
    "表计低计": (
        "现场校验表计精度",
        "比对钳形表实测与表计读数",
        "检查接线与互感器变比",
    ),
    "口径调整": (
        "核对计量口径变更通知",
        "确认分项归属是否调整",
        "与能源平台对账口径",
    ),
    "季节性负荷爬升": (
        "拉长时间窗观察趋势斜率",
        "对照气象温度数据确认季节性",
        "比对去年同期爬升幅度",
    ),
    "设备老化效率下降": (
        "核对设备役龄与维保记录",
        "比对同型号新设备能耗基线",
        "安排能效检测",
    ),
    "管线损耗渐变": (
        "检查管段保温层状况",
        "核对同期漏损点维修记录",
        "比对管段两端累计差值趋势",
    ),
    "使用习惯变化": (
        "核对作息台账调整记录",
        "对照同楼栋同类表计走势",
        "现场访谈使用科室确认习惯变化",
    ),
    "季节性回落": (
        "对照季节曲线与空调季结束时间",
        "比对去年同期回落幅度",
        "确认是否逐年正常回落",
    ),
    "部分设备停用": (
        "核对停用设备清单与停用时间",
        "确认停用区域计量是否拆分",
        "查看停用设备状态记录",
    ),
    "节能改造生效": (
        "核对节能改造验收记录",
        "比对改造前后同窗用量",
        "确认改造范围与计量分区对应关系",
    ),
    "单点抄表错误": (
        "回查该采样点源行与相邻点",
        "与能源平台读数交叉核对",
        "确认是否按坏点剔除后重跑",
    ),
    "瞬时大功率设备": (
        "现场核查瞬时大设备使用记录",
        "调取该时点设备启停日志",
        "比对同母线其他表计有无同步尖峰",
    ),
    "表计跳变": (
        "核对跳变时点有无换表记录",
        "回查源行表计编号与楼栋归属",
        "现场核对表计接线",
    ),
    "抄表漏计": (
        "回查源行缺漏时段",
        "核对抄表周期完整性",
        "与能源平台读数对账",
    ),
    "瞬时停写": (
        "检查采集通道停写日志",
        "确认停写时段与缺数标记",
        "核对补抄记录",
    ),
    "区域性事件（施工/活动）": (
        "核对施工 / 活动报批记录",
        "确认事件时间窗与聚集窗是否吻合",
        "查看现场通知与活动日志",
    ),
    "集群设备同启": (
        "核对同组表计清单与启停记录",
        "比对同启时点是否一致",
        "查看控制回路接线与联动设置",
    ),
    "采集批量错抄": (
        "回查批量导入源文件行号",
        "核对导入映射配置",
        "与原始台账抽查比对",
    ),
    "区域批量漏抄": (
        "核对漏抄区域清单",
        "确认补抄计划与时间",
        "回查采集通道覆盖范围",
    ),
    "同停机组": (
        "核对机组停役台账",
        "确认停役时间与异常窗是否吻合",
        "查看机组状态记录",
    ),
}


@dataclass(frozen=True)
class AttributionResult:
    """一条归因结果（待核查候选，不是定性结论）。

    * ``hypothesis``：≤ ``max_candidates`` 个候选原因，措辞「疑似 / 候选原因」；
    * ``next_checks``：与 ``hypothesis`` 一一对应的取证动作清单；
    * ``mode``：``'model'``（模型在受限候选集内产出）或
      ``'template-fallback'``（模板降级，不静默）；
    * ``cited_source_rows``：每条候选引用的证据行 source_row 汇总，
      必须都能在入参 ``evidence_source_rows`` 中找到；
    * ``rejected_candidates``：被拒候选及原因（越界 / 违规词 / 无证据 /
      超上限 / 格式不合法），供内核写审计与人工追溯。
    """

    hypothesis: tuple[str, ...]
    next_checks: tuple[tuple[str, ...], ...]
    mode: str
    cited_source_rows: tuple[int, ...]
    rejected_candidates: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in (ATTRIBUTION_MODE_MODEL, ATTRIBUTION_MODE_FALLBACK):
            raise ValueError(f"mode 必须是 model / template-fallback，实为 {self.mode!r}")
        if len(self.hypothesis) != len(self.next_checks):
            raise ValueError("hypothesis 与 next_checks 必须一一对应")
        for text in self.hypothesis:
            for word in BANNED_WORDS:
                if word in text:
                    raise ValueError(f"候选原因含定性词 {word!r}：{text!r}")


def _normalize_direction(direction: str) -> str:
    normalized = (direction or "").strip().lower()
    return normalized if normalized in ("high", "low") else ""


def _candidate_set(anomaly_type: str, direction: str) -> tuple[str, ...]:
    """受限候选集；坏表挂账类 / 未知形态 → 空集（不出归因候选）。"""
    return CANDIDATE_REASONS.get((anomaly_type, _normalize_direction(direction)), ())


def _checks_for(reason: str, model_checks: Sequence[Any] | None) -> tuple[str, ...]:
    """模型给的取证动作为空时按 NEXT_CHECKS 模板兜底。"""
    cleaned = tuple(str(c).strip() for c in (model_checks or ()) if str(c).strip())
    if cleaned:
        return cleaned
    return NEXT_CHECKS.get(reason, ())


def _template_result(
    anomaly_type: str,
    direction: str,
    evidence_source_rows: Sequence[int],
    max_candidates: int,
    rejected: tuple[str, ...],
) -> AttributionResult:
    """模板降级：固定归因模板查表，只给候选方向，不给定性结论。"""
    template = template_attribution(anomaly_type, direction, [])
    causes = list(template["candidate_causes"])[:max_candidates]
    checks = list(template["next_checks"])
    paired: list[tuple[str, ...]] = []
    for i, cause in enumerate(causes):
        if i < len(checks):
            # checks[i] 是单条取证动作字符串；next_checks 是「逐候选一组动作」，
            # 故包成单元素元组 (checks[i],)——勿用 tuple(checks[i])（那会把字符串
            # 拆成字符元组，是 benchmark 前置发现并上报的缺陷）。
            paired.append((checks[i],))
        else:
            # 模板动作少于候选时按候选原因查 NEXT_CHECKS 兜底（去「疑似」前缀）
            paired.append(_checks_for(cause.removeprefix("疑似"), None))
    cited = tuple(int(r) for r in evidence_source_rows)
    return AttributionResult(
        hypothesis=tuple(causes),
        next_checks=tuple(paired),
        mode=ATTRIBUTION_MODE_FALLBACK,
        cited_source_rows=cited,
        rejected_candidates=rejected,
    )


def _build_prompt(
    anomaly_type: str,
    direction: str,
    candidates: Sequence[str],
    evidence_source_rows: Sequence[int],
    past_conclusion: str,
    max_candidates: int,
) -> str:
    """受限候选集 + 往次结论 + 证据行摘要进 prompt；模型只能在集合内挑。"""
    lines = [
        "你是医院分项用能异常检测系统的归因协办，只产出待人工复核的候选方向，",
        "不得给出定性结论。请针对下面这条异常给出候选原因与取证动作。",
        "",
        f"异常类型（anomaly_type）：{anomaly_type}",
        f"方向（direction）：{direction}",
        "",
        f"受限候选集（reason 只能从中挑选，最多 {max_candidates} 个）：",
    ]
    lines.extend(f"  {i + 1}. {c}" for i, c in enumerate(candidates))
    lines.append("")
    if past_conclusion.strip():
        lines.append("往次现场结论（上下文参考，不得照抄为定性结论）：")
        lines.append(f"  {past_conclusion.strip()}")
        lines.append("")
    lines.append("证据行 source_row 列表（每条候选必须引用其中至少一个）：")
    lines.append(f"  {list(int(r) for r in evidence_source_rows)}")
    lines.append("")
    lines.append(
        "措辞要求：只允许「疑似 / 候选原因 / 建议核查 / 可能」framing；"
        f"禁止出现 {'、'.join(BANNED_WORDS)} 等定性词。"
    )
    lines.append(
        '输出 JSON（且仅输出该 JSON）：{"hypotheses": '
        '[{"reason": str, "next_checks": [str], "source_rows": [int]}]}'
    )
    return "\n".join(lines)


def attribute(
    anomaly_type: str,
    direction: str,
    evidence_source_rows: list[int],
    gateway: Any | None = None,
    past_conclusion: str = "",
    max_candidates: int = 3,
) -> AttributionResult:
    """领域归因翻译主入口。

    参数：

    * ``anomaly_type`` / ``direction``：形态分类器（id 29）产出；
    * ``evidence_source_rows``：证据行 source_row 列表（可核对引用）；
    * ``gateway``：``ModelGateway`` 或 ``None``（None / 调用失败 → 模板降级）；
    * ``past_conclusion``：往次现场结论（非空时作 prompt 上下文）；
    * ``max_candidates``：候选上限（默认 3）。

    返回 :class:`AttributionResult`；``mode`` 显式标记模型路径或模板降级，
    被拒候选与原因进 ``rejected_candidates``（降级不静默，审计由内核写）。
    """
    rows = [int(r) for r in (evidence_source_rows or [])]
    allowed_rows = set(rows)
    candidates = _candidate_set(anomaly_type, direction)

    # 坏表挂账类 / 未知形态：无受限候选集，直接模板（不调模型）
    if not candidates or gateway is None:
        return _template_result(anomaly_type, direction, rows, max_candidates, ())

    prompt = _build_prompt(
        anomaly_type, direction, candidates, rows, past_conclusion, max_candidates
    )
    try:
        payload = gateway.complete_json(
            prompt, ATTRIBUTION_HYPOTHESIS_SCHEMA, purpose="attribution"
        )
    except ModelGatewayError:
        # ModelError / ModelUnavailable / SchemaValidationError 都走模板降级
        return _template_result(anomaly_type, direction, rows, max_candidates, ())
    if not isinstance(payload, dict):
        return _template_result(anomaly_type, direction, rows, max_candidates, ())

    hypotheses = payload.get("hypotheses")
    if not isinstance(hypotheses, list):
        return _template_result(anomaly_type, direction, rows, max_candidates, ())

    accepted: list[tuple[str, tuple[str, ...]]] = []  # (reason, checks)
    cited_rows: list[int] = []
    rejected: list[str] = []
    banned_hit = False

    for item in hypotheses:
        if not isinstance(item, dict):
            rejected.append(f"候选格式不合法（非 object）：{item!r}")
            continue
        reason = str(item.get("reason") or "").strip()
        if not reason:
            rejected.append("候选格式不合法（reason 为空）")
            continue

        # 1) 措辞约束：定性词命中 → 丢弃该候选并整体降级模板
        raw_checks = item.get("next_checks")
        check_texts = [str(c) for c in (raw_checks or ()) if isinstance(c, (str, int, float))]
        hit = next(
            (w for w in BANNED_WORDS if w in reason or any(w in t for t in check_texts)),
            None,
        )
        if hit is not None:
            banned_hit = True
            rejected.append(f"候选 {reason!r} 含定性词 {hit!r}，丢弃并降级模板")
            continue

        # 2) 受限候选集：越界即拒，绝不静默扩集
        if reason not in candidates:
            rejected.append(f"候选 {reason!r} 越出受限候选集，拒绝入库")
            continue

        # 3) 证据约束：必须引用至少一个存在的证据行
        cited = [int(r) for r in (item.get("source_rows") or []) if _is_int(r)]
        valid_cited = [r for r in cited if r in allowed_rows]
        if not valid_cited:
            rejected.append(f"候选 {reason!r} 无证据行支撑（source_rows={cited}），不入库")
            continue

        # 4) 上限：多余的拒绝
        if len(accepted) >= max_candidates:
            rejected.append(f"候选 {reason!r} 超出上限（>{max_candidates}），拒绝入库")
            continue
        if any(r == reason for r, _ in accepted):
            rejected.append(f"候选 {reason!r} 重复，拒绝入库")
            continue

        accepted.append((reason, _checks_for(reason, raw_checks)))
        cited_rows.extend(valid_cited)

    if banned_hit:
        # 违规词命中：整个结果降级到模板（rejected 记录保留，不静默）
        return _template_result(anomaly_type, direction, rows, max_candidates, tuple(rejected))
    if not accepted:
        return _template_result(anomaly_type, direction, rows, max_candidates, tuple(rejected))

    deduped: list[int] = []
    for r in cited_rows:
        if r not in deduped:
            deduped.append(r)
    return AttributionResult(
        hypothesis=tuple(reason for reason, _ in accepted),
        next_checks=tuple(checks for _, checks in accepted),
        mode=ATTRIBUTION_MODE_MODEL,
        cited_source_rows=tuple(deduped),
        rejected_candidates=tuple(rejected),
    )


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


__all__ = [
    "ALLOWED_FRAMINGS",
    "ATTRIBUTION_HYPOTHESIS_SCHEMA",
    "BANNED_WORDS",
    "CANDIDATE_REASONS",
    "NEXT_CHECKS",
    "AttributionResult",
    "attribute",
]