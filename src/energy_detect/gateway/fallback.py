"""降级路径（id 25）：选型回落规则路由 + 归因回落固定模板。

模型不可达时产品必须还能用，且**不能假装正常**。纪律（spec.md「AI 边界」
+ id 25 steps）：

* 选型降级 = 规则路由：按 KB 默认序从候选集取首个可用检测器，产出
  ``detector_name + contamination + source='kb_default'`` 的计划；
* 归因降级 = 固定归因模板：按 ``anomaly_type × direction`` 查表，模板只给
  **候选方向**不给定性结论，措辞「机器初判 · 待人工复核」；
* 任何降级结果一律标 ``routing_mode='rule-fallback'`` /
  ``attribution_mode='template-fallback'``，并写审计（action
  ``model_fallback``，detail 含原 ``error_code``）；
* **降级结果不得触发派单**：fallback 产出的 Ticket 候选带
  ``machine_preliminary=True`` 与不可派单标记字段 ``dispatchable=False``；
  确认闸门（id 36）在客户端层拦截，本模块从结构上保证派单调用方可以一眼
  看出「这条不能自动发」。

源产品语义参照（``github_ref`` 摘录，只读证据，产品代码不 import）：LLM
失败时发 ``RuntimeWarning`` 并回落规则路由；本实现把「回落」显式化、可审计
化、不可派单化。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from ..ledger import Ledger
from .model_gateway import ModelGateway, ModelGatewayError

# --------------------------------------------------------------------------
# 降级标记常量
# --------------------------------------------------------------------------

ROUTING_MODE_FALLBACK = "rule-fallback"
ATTRIBUTION_MODE_FALLBACK = "template-fallback"
ROUTING_MODE_MODEL = "model"
ATTRIBUTION_MODE_MODEL = "model"

#: 降级结论统一措辞：只给候选方向，不给定性结论
MARKER_TEXT = "机器初判 · 待人工复核"

#: 模型选型响应的最小 schema（detector_name 必填；contamination 可选）
ROUTING_PLAN_SCHEMA: dict[str, Any] = {
    "required": ["detector_name"],
    "properties": {"detector_name": "str", "contamination": "float"},
}

#: 模型归因响应的最小 schema（候选原因与取证动作必填）
ATTRIBUTION_SCHEMA: dict[str, Any] = {
    "required": ["candidate_causes", "next_checks"],
    "properties": {"candidate_causes": "list", "next_checks": "list"},
}

#: 模型不可用时的默认污染度（与检测器知识库默认序一致）
DEFAULT_CONTAMINATION = 0.1


# --------------------------------------------------------------------------
# 选型降级：规则路由（KB 默认序）
# --------------------------------------------------------------------------


def rule_fallback_plan(candidates: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """按 KB 默认序从候选集产出回落检测计划。

    候选集由调用方传入（id 8 的 ``planning.py`` 构建，本 task 不建 KB）：
    每个候选是 ``{detector_name, contamination?, kb_rank?, enabled?}``；
    列表顺序即 KB 默认序，带 ``kb_rank`` 时按 ``kb_rank`` 升序。取首个
    ``enabled`` 且有 ``detector_name`` 的候选。

    产出计划带 ``source='kb_default'``、``routing_mode='rule-fallback'``、
    ``machine_preliminary=True`` 与 ``dispatchable=False``（降级结果不得
    触发派单）。候选集为空或全部不可用时显式报错，不产出空计划。
    """
    if not candidates:
        raise ValueError(
            "候选集为空：无法产出规则回落计划（受限候选集构建见 id 8 planning.py）"
        )
    has_rank = any("kb_rank" in candidate for candidate in candidates)
    ordered = (
        sorted(candidates, key=lambda c: c.get("kb_rank", 0))
        if has_rank
        else list(candidates)
    )
    chosen: dict[str, Any] | None = None
    for candidate in ordered:
        if candidate.get("enabled", True) and str(candidate.get("detector_name") or "").strip():
            chosen = candidate
            break
    if chosen is None:
        raise ValueError("候选集中没有可用检测器：全部被禁用或缺 detector_name")

    contamination = chosen.get("contamination")
    return {
        "detector_name": str(chosen["detector_name"]).strip(),
        "contamination": float(contamination) if contamination is not None else DEFAULT_CONTAMINATION,
        "source": "kb_default",
        "routing_mode": ROUTING_MODE_FALLBACK,
        "machine_preliminary": True,
        "dispatchable": False,
        "marker": MARKER_TEXT,
    }


# --------------------------------------------------------------------------
# 归因降级：固定归因模板表（anomaly_type × direction 查表）
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Template:
    """固定归因模板：只给候选原因与取证动作，不给定性结论。"""

    candidate_causes: tuple[str, ...]
    next_checks: tuple[str, ...]


#: 模板表：(anomaly_type, direction) → 模板；direction 无关的用 "*"
_ATTRIBUTION_TABLE: dict[tuple[str, str], _Template] = {
    ("deviation_high", "high"): _Template(
        candidate_causes=(
            "疑似夜间空调启停变化",
            "疑似设备空转或新增负荷",
            "疑似抄表口径变化（倍率 / 分表错位）",
        ),
        next_checks=(
            "查该楼层夜间空调启停记录",
            "核对本期与往期抄表倍率",
            "现场核查有无新增用电设备",
        ),
    ),
    ("deviation_high", "low"): _Template(
        candidate_causes=(
            "疑似负荷转移至同楼其他分项表",
            "疑似抄表漏计或止码回退",
            "疑似作息调整导致分桶窗口错配",
        ),
        next_checks=(
            "核对同楼栋其他表计是否同步偏高",
            "回查抄表源行有无漏抄",
            "对照楼栋作息表确认分桶窗口",
        ),
    ),
    ("deviation_low", "low"): _Template(
        candidate_causes=(
            "疑似季节性回落或停用检修",
            "疑似分项计量错位",
            "疑似采集缺数导致本期用量偏低",
        ),
        next_checks=(
            "核对同期历史与作息安排",
            "确认该层有无停用 / 检修计划",
            "回查采集通道缺失时段",
        ),
    ),
    ("deviation_low", "high"): _Template(
        candidate_causes=(
            "疑似抄表周期错位（多计一期）",
            "疑似表计反转或止码异常",
            "疑似口径冲突",
        ),
        next_checks=(
            "核对抄表起止日期与上期是否重叠",
            "现场核对表计止码方向",
            "按「口径不明·不可判定」复核",
        ),
    ),
    ("step_up", "*"): _Template(
        candidate_causes=(
            "疑似换表或倍率变更未同步台账",
            "疑似阶跃性负荷投入（新设备投运）",
            "疑似抄表口径切换",
        ),
        next_checks=(
            "核对换表台账（meter_change）",
            "核对倍率前后取值",
            "现场核查阶跃时点有无设备投运",
        ),
    ),
    ("drift", "*"): _Template(
        candidate_causes=(
            "疑似设备老化或能效衰减",
            "疑似季节性渐变叠加",
            "疑似作息缓慢变化",
        ),
        next_checks=(
            "拉长时间窗观察漂移斜率",
            "对照同楼栋同类表计是否同步漂移",
            "核对维保记录",
        ),
    ),
    ("spike", "*"): _Template(
        candidate_causes=(
            "疑似单点抄表错误",
            "疑似瞬时大负荷冲击",
            "疑似采集毛刺",
        ),
        next_checks=(
            "回查该采样点源行与相邻点",
            "现场核对有无瞬时大设备使用",
            "确认是否需要按坏点剔除后重跑",
        ),
    ),
    ("outlier_cluster", "*"): _Template(
        candidate_causes=(
            "疑似局部用能习惯变化（聚集出现）",
            "疑似该分项下多台表计共因",
            "疑似台账作息与实际不符",
        ),
        next_checks=(
            "核对聚集窗口内同组表计清单",
            "对照楼栋作息表与现场实际",
            "人工复核聚集时段原始读数",
        ),
    ),
    ("constant", "*"): _Template(
        candidate_causes=(
            "疑似表计卡死或采集通道故障（恒值）",
            "疑似计划停用但状态未更新",
        ),
        next_checks=(
            "现场核对表计显示与采集值",
            "确认是否应转坏表挂账分支（不进待核查队列）",
        ),
    ),
    ("zero_rate", "*"): _Template(
        candidate_causes=(
            "疑似零值率异常（表计疑似故障）",
            "疑似停用 / 空租时段未剔除",
        ),
        next_checks=(
            "核对同楼栋同类表计零值分布",
            "确认停用记录与作息台账",
            "必要时转坏表挂账",
        ),
    ),
    ("jump", "*"): _Template(
        candidate_causes=(
            "疑似跳变（非换表时点的用量突变）",
            "疑似抄表行错位或串表",
        ),
        next_checks=(
            "核对跳变时点有无换表记录",
            "回查源行表计编号与楼栋归属",
            "现场核对表计接线",
        ),
    ),
    ("multiplier_mismatch", "*"): _Template(
        candidate_causes=(
            "疑似倍率错配（cum_value 差分 × 倍率 ≠ 本期用量）",
            "疑似换表后倍率未更新",
        ),
        next_checks=(
            "按 R2 复核倍率口径",
            "核对换表台账倍率前后值",
            "口径不明期间不出判定（拒判）",
        ),
    ),
    ("meter_change_step", "*"): _Template(
        candidate_causes=(
            "疑似换表点前后跨段比对（R1：换表阶跃不判用能异常）",
            "疑似换表台账缺失导致误分段",
        ),
        next_checks=(
            "确认基线是否已按换表点分段",
            "补录换表台账后重跑",
            "跨段不比对",
        ),
    ),
}

#: 未知异常形态的兜底模板：仍走模板回落，但明说候选待判定
_GENERIC_TEMPLATE = _Template(
    candidate_causes=("未知异常形态：候选原因待模型恢复后重跑或人工判定",),
    next_checks=(
        "人工复核原始证据行",
        "等待模型网关恢复后重跑归因",
    ),
)


def _lookup_template(anomaly_type: str, direction: str) -> _Template:
    normalized = (direction or "").strip().lower()
    if normalized not in ("high", "low"):
        normalized = "*"
    return (
        _ATTRIBUTION_TABLE.get((anomaly_type, normalized))
        or _ATTRIBUTION_TABLE.get((anomaly_type, "*"))
        or _GENERIC_TEMPLATE
    )


def _evidence_ts(row: Any) -> Any:
    if isinstance(row, dict):
        return row.get("ts")
    return getattr(row, "ts", None)


def _summarize_evidence(rows: Sequence[Any]) -> dict[str, Any]:
    """证据行摘要：只给条数与时间范围，不给业务明细全文。"""
    if not rows:
        return {"count": 0}
    summary: dict[str, Any] = {"count": len(rows)}
    timestamps = [ts for ts in (_evidence_ts(r) for r in rows) if ts is not None]
    if timestamps:
        try:
            summary["first_ts"] = str(min(timestamps))
            summary["last_ts"] = str(max(timestamps))
        except TypeError:  # 混合类型（datetime 与字符串）时退回首末原值
            summary["first_ts"] = str(timestamps[0])
            summary["last_ts"] = str(timestamps[-1])
    return summary


def template_attribution(
    anomaly_type: str,
    direction: str,
    evidence_rows: Iterable[Any] | None = None,
) -> dict[str, Any]:
    """固定归因模板查表：按 ``anomaly_type × direction`` 产出候选方向。

    模板只给候选原因与取证动作，**不给定性结论**；结果带
    ``attribution_mode='template-fallback'``、``machine_preliminary=True``
    与 ``dispatchable=False``（降级结果不得触发派单）。
    """
    template = _lookup_template(anomaly_type, direction)
    rows = list(evidence_rows or ())
    return {
        "anomaly_type": anomaly_type,
        "direction": direction,
        "candidate_causes": list(template.candidate_causes),
        "next_checks": list(template.next_checks),
        "conclusion": MARKER_TEXT,
        "evidence_summary": _summarize_evidence(rows),
        "attribution_mode": ATTRIBUTION_MODE_FALLBACK,
        "machine_preliminary": True,
        "dispatchable": False,
        "marker": MARKER_TEXT,
    }


# --------------------------------------------------------------------------
# 审计：降级一律写 model_fallback（含原 error_code）
# --------------------------------------------------------------------------


def _audit_fallback(
    ledger: Ledger | None,
    *,
    gateway: ModelGateway,
    prompt: str,
    origin: str,
    error_code: str,
    reason: str,
    mode: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """降级写审计：audit 表 action ``model_fallback`` + model_call 表
    ``fallback_used=1``（把降级事件与原始失败调用关联起来）。"""
    if ledger is None:
        return
    prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    detail: dict[str, Any] = {
        "origin": origin,
        "error_code": error_code,
        "reason": reason,
        "fallback_mode": mode,
    }
    if extra:
        detail.update(extra)
    ledger.add_audit(actor="system", action="model_fallback", meter_id="", period="", detail=detail)
    ledger.record_model_call(
        purpose=origin,
        model=gateway.model,
        base_url_host=gateway.base_url_host,
        latency_ms=None,
        prompt_sha256=prompt_sha256,
        response_sha256="",
        schema_ok=None,
        error_code=error_code,
        fallback_used=True,
    )


# --------------------------------------------------------------------------
# 编排：模型优先，失败即降级（业务层调用入口）
# --------------------------------------------------------------------------


def _degrade_routing(
    gateway: ModelGateway,
    candidates: Sequence[dict[str, Any]],
    prompt: str,
    error_code: str,
    reason: str,
    ledger: Ledger | None,
) -> dict[str, Any]:
    plan = rule_fallback_plan(candidates)
    plan["error_code"] = error_code
    plan["fallback_reason"] = reason
    _audit_fallback(
        ledger,
        gateway=gateway,
        prompt=prompt,
        origin="routing",
        error_code=error_code,
        reason=reason,
        mode=ROUTING_MODE_FALLBACK,
        extra={"detector_name": plan["detector_name"]},
    )
    return plan


def plan_with_fallback(
    gateway: ModelGateway,
    candidates: Sequence[dict[str, Any]],
    *,
    prompt: str,
    ledger: Ledger | None = None,
    purpose: str = "routing",
) -> dict[str, Any]:
    """选型入口：模型优先；调用失败或选型越出候选集 → 回落规则路由。

    越界即拒（id 8 纪律）：模型选到候选集外的检测器时拒绝该计划并回落，
    ``error_code='ROUTING_OUT_OF_BOUNDS'``，绝不静默扩候选集。
    """
    try:
        plan = gateway.complete_json(prompt, ROUTING_PLAN_SCHEMA, purpose=purpose)
    except ModelGatewayError as exc:
        return _degrade_routing(gateway, candidates, prompt, exc.error_code, f"模型调用失败：{exc}", ledger)

    allowed = {str(c.get("detector_name", "")).strip() for c in candidates}
    chosen = str(plan.get("detector_name", "")).strip()
    if chosen not in allowed:
        return _degrade_routing(
            gateway, candidates, prompt,
            "ROUTING_OUT_OF_BOUNDS",
            f"模型选型越出候选集：{chosen!r}（候选集：{sorted(allowed)}）",
            ledger,
        )
    plan["routing_mode"] = ROUTING_MODE_MODEL
    return plan


def _degrade_attribution(
    gateway: ModelGateway,
    anomaly_type: str,
    direction: str,
    evidence_rows: Sequence[Any] | None,
    prompt: str,
    error_code: str,
    reason: str,
    ledger: Ledger | None,
) -> dict[str, Any]:
    result = template_attribution(anomaly_type, direction, evidence_rows)
    result["error_code"] = error_code
    result["fallback_reason"] = reason
    _audit_fallback(
        ledger,
        gateway=gateway,
        prompt=prompt,
        origin="attribution",
        error_code=error_code,
        reason=reason,
        mode=ATTRIBUTION_MODE_FALLBACK,
        extra={"anomaly_type": anomaly_type, "direction": direction},
    )
    return result


def attribute_with_fallback(
    gateway: ModelGateway,
    anomaly_type: str,
    direction: str,
    evidence_rows: Iterable[Any] | None = None,
    *,
    prompt: str,
    ledger: Ledger | None = None,
    purpose: str = "attribution",
) -> dict[str, Any]:
    """归因入口：模型优先；调用失败 → 回落固定归因模板。"""
    rows = list(evidence_rows or ())
    try:
        result = gateway.complete_json(prompt, ATTRIBUTION_SCHEMA, purpose=purpose)
    except ModelGatewayError as exc:
        return _degrade_attribution(
            gateway, anomaly_type, direction, rows, prompt, exc.error_code,
            f"模型调用失败：{exc}", ledger,
        )
    result["attribution_mode"] = ATTRIBUTION_MODE_MODEL
    return result


__all__ = [
    "ATTRIBUTION_MODE_FALLBACK",
    "ATTRIBUTION_MODE_MODEL",
    "ATTRIBUTION_SCHEMA",
    "DEFAULT_CONTAMINATION",
    "MARKER_TEXT",
    "ROUTING_MODE_FALLBACK",
    "ROUTING_MODE_MODEL",
    "ROUTING_PLAN_SCHEMA",
    "attribute_with_fallback",
    "plan_with_fallback",
    "rule_fallback_plan",
    "template_attribution",
]