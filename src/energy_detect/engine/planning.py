"""受限候选集选型 + 越界即拒（Task 8）与候选集/优先级轴映射 + 院内禁用
检测器清单（Task 24）。

本模块是「模型输出不可信」纪律的落点。源产品证据（``github_ref/pyod/``
摘录，**只读，产品代码不 import**）：

- ``ad_engine.py:210 plan_detection(profile, priority, constraints, top_k,
  llm_client, llm_strict)``：选型主入口签名形状；
- ``ad_engine.py:255-273``：llm_client 失败 → ``RuntimeWarning`` + 回落规则
  路由；``PYOD3_LLM_STRICT=1``（本实现对应 ``ENERGY_DETECT_LLM_STRICT=1``）
  才重抛；显式 ``llm_strict`` 形参优先于环境变量；
- ``ad_engine.py:585 _plan_via_llm``：get_kb_for_routing 建受限上下文 →
  build_routing_prompt → llm_client(prompt) → parse_routing_response →
  **解析后再用受限上下文校验**，选择 ⊄ allowed 集合即抛 ``RoutingParseError``
  （:599-611），**绝不静默扩候选集**；
- ``_kb_router.py``：evaluate_rules / rule_matches / eval_condition /
  make_plan 闭合 schema / suggest_alternative（移植见 ``engine/kb.py``）。

院内裁剪（Task 8 step 4）：主判定集合 = KB 中 ``status='shipped'`` 且
``data_types`` 含 ``time_series`` 的 kshape / matrix_profile /
spectral_residual / iforest / ecod；兜底 iforest / ecod。
``time_series_od``（``status='unavailable_no_torch'``）默认不启用，
``allow_torch_detectors=True`` 才进候选且计划 ``torch_enabled=True`` 留痕；
LSTMAD / AnomalyTransformer / SAND 等需 torch 的深度检测器以
``status='disabled_in_hospital'`` 存在于 KB，**永不**进 shipped 候选集。

优先级轴（Task 24）：``priority ∈ {few_false_positive, few_false_negative,
balanced}``，各档 ``top_k`` 与排序依据由 KB ``priority_axes`` 给出
（少误报按 ``precision_rank`` 取前 2 / 少漏报按 ``recall_rank`` 取前 3 /
均衡按 ``TSB_AD_overall`` 取前 3）——同一画像三档给三套候选序，由岗位选择
而不是写死在代码里。``exclude_detectors``（constraints 或 config.toml
``[priority]``）命中即从候选剔除，计划 ``excluded`` / ``exclude_reasons``
留痕；**空清单行为不变**（不因空配置改变候选集）。

形态输入（Task 8 step 1）：``observed_shape``（id 29 ``classify_shape``
产出）非空时，``shapes.SHAPE_DETECTOR_PREFERENCE`` 命中的检测器排前
（形态判定优先于异常判定），其余仍按优先级轴排序；缺省 ``''`` 不影响
任何行为。

计划自审（Task 8 step 3）：:func:`audit_plan` 检查每个检测器在 KB 有条目
且 ``status='shipped'``（或 torch 留痕成立）、模态匹配、contamination 合法；
:func:`plan_detection` 产出前自审，问题列表非空即抛 ``ValueError`` 显式报错
（不降级产出脏计划）。候选集为空（全部被排除）同样抛 ``ValueError`` 并点名
被排除项，不产出空计划。

落盘可复核：:meth:`DetectionPlan.to_dict` / :meth:`DetectionPlan.from_dict`
往返一致；verdict 表 ``detector_plan`` 列存 ``to_dict()`` 的 JSON。
"""

from __future__ import annotations

import json
import os
import warnings
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from ..config import load_app_config
from .kb import KnowledgeBase, load_kb
from .shapes import SHAPE_DETECTOR_PREFERENCE

# --------------------------------------------------------------------------
# 错误与常量
# --------------------------------------------------------------------------


class RoutingParseError(Exception):
    """模型选型响应非法或越出受限候选集：越界即拒（照源 _llm.py 语义，
    源 ``RoutingParseError`` 经 ad_engine.py:599-611 抛出）。"""


#: 计划来源枚举（DetectionPlan.source）
SOURCE_KB_DEFAULT = "kb_default"
SOURCE_LLM = "llm"
SOURCE_RULE_FALLBACK = "rule-fallback"
SOURCE_PRIORITY_AXIS = "priority-axis"
VALID_SOURCES = (SOURCE_KB_DEFAULT, SOURCE_LLM, SOURCE_RULE_FALLBACK, SOURCE_PRIORITY_AXIS)

#: 路由模式枚举（DetectionPlan.routing_mode）
ROUTING_MODE_RULE = "rule"
ROUTING_MODE_LLM = "llm"
ROUTING_MODE_RULE_FALLBACK = "rule-fallback"
VALID_ROUTING_MODES = (ROUTING_MODE_RULE, ROUTING_MODE_LLM, ROUTING_MODE_RULE_FALLBACK)

#: 默认污染度（KB 条目缺 default_contamination 时兜底；与 gateway/fallback.py
#: DEFAULT_CONTAMINATION=0.1 同值）
DEFAULT_CONTAMINATION = 0.10

#: 院内禁用清单命中原因（plan.exclude_reasons 的值）
EXCLUDE_REASON_HOSPITAL_LIST = "excluded_by_hospital_list"

#: 严格模式环境变量（照源 PYOD3_LLM_STRICT=1 语义，:260-266）
LLM_STRICT_ENV = "ENERGY_DETECT_LLM_STRICT"


# --------------------------------------------------------------------------
# 检测计划（闭合 schema，落盘可复核）
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DetectionPlan:
    """一次选型产出的检测计划（frozen：产出后不可改，落盘即证据）。"""

    detector_name: str
    contamination: float
    source: str  # 'kb_default'|'llm'|'rule-fallback'|'priority-axis'
    priority: str  # 'few_false_positive'|'few_false_negative'|'balanced'
    observed_shape: str = ""
    #: 命中院内禁用清单而剔除的候选（id 24）
    excluded: tuple[str, ...] = ()
    #: {被剔除检测器: 剔除原因}（'excluded_by_hospital_list'）
    exclude_reasons: dict = field(default_factory=dict)
    #: 备选计划条目：{detector_name, contamination, reason, evidence, confidence}
    alternatives: tuple[dict, ...] = ()
    routing_mode: str = ROUTING_MODE_RULE  # 'rule'|'llm'|'rule-fallback'
    reason: str = ""
    evidence: tuple[str, ...] = ()
    confidence: float = 0.5
    #: 深度检测器留痕（Task 8 step 3）：allow_torch_detectors=True 且计划含
    #: requires_torch 检测器时为 True
    torch_enabled: bool = False

    def to_dict(self) -> dict:
        """导出为 JSON 安全 dict（tuple → list），落盘可复核。"""
        return {
            "detector_name": self.detector_name,
            "contamination": self.contamination,
            "source": self.source,
            "priority": self.priority,
            "observed_shape": self.observed_shape,
            "excluded": list(self.excluded),
            "exclude_reasons": dict(self.exclude_reasons),
            "alternatives": [dict(a) for a in self.alternatives],
            "routing_mode": self.routing_mode,
            "reason": self.reason,
            "evidence": list(self.evidence),
            "confidence": self.confidence,
            "torch_enabled": self.torch_enabled,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "DetectionPlan":
        """从 :meth:`to_dict` 还原（必填四键缺失显式报错；未知键忽略）。"""
        if not isinstance(d, dict):
            raise ValueError(f"DetectionPlan.from_dict 输入必须是 dict，实为 {type(d).__name__}")
        missing = [k for k in ("detector_name", "contamination", "source", "priority") if k not in d]
        if missing:
            raise ValueError(f"DetectionPlan 缺必填键：{missing}")
        return cls(
            detector_name=str(d["detector_name"]),
            contamination=float(d["contamination"]),
            source=str(d["source"]),
            priority=str(d["priority"]),
            observed_shape=str(d.get("observed_shape", "")),
            excluded=tuple(str(x) for x in (d.get("excluded") or ())),
            exclude_reasons=dict(d.get("exclude_reasons") or {}),
            alternatives=tuple(dict(a) for a in (d.get("alternatives") or ())),
            routing_mode=str(d.get("routing_mode", ROUTING_MODE_RULE)),
            reason=str(d.get("reason", "")),
            evidence=tuple(str(x) for x in (d.get("evidence") or ())),
            confidence=float(d.get("confidence", 0.5)),
            torch_enabled=bool(d.get("torch_enabled", False)),
        )


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------


def _as_profile_dict(profile: Any) -> dict:
    """画像入参归一：MeterProfile（有 to_dict）或 dict。"""
    to_dict = getattr(profile, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    if isinstance(profile, dict):
        return dict(profile)
    raise ValueError(
        "profile 必须是 MeterProfile（含 to_dict()）或 dict，"
        f"实为 {type(profile).__name__}"
    )


def _resolve_exclusions(constraints: dict | None) -> tuple[set[str], str]:
    """院内禁用清单：constraints['exclude_detectors'] 优先，缺省读
    config.toml ``[priority].exclude_detectors``（Task 24 step 2）。

    返回 (剔除集合, 来源说明)。空清单与不传清单行为一致（集合为空 →
    候选集不变）。
    """
    constraints = constraints or {}
    if "exclude_detectors" in constraints:
        raw = constraints.get("exclude_detectors") or []
        return {str(x) for x in raw}, "constraints"
    cfg = load_app_config()
    return {str(x) for x in (cfg.priority.exclude_detectors or [])}, "config.toml[priority]"


def _eligible_universe(
    kb: KnowledgeBase,
    target_modality: str,
    data_type_strict: bool,
    allow_torch: bool,
) -> list[str]:
    """模态 + torch 纪律过滤后的候选全集（未施加排除清单），用于记录
    「命中禁用清单的剔除项」。``disabled_in_hospital`` 永不在内。"""
    out: list[str] = []
    for entry in kb.detectors:
        name = str(entry.get("name"))
        status = entry.get("status")
        if status == "disabled_in_hospital":
            continue
        if status == "unavailable_no_torch" and not allow_torch:
            continue
        if status not in ("shipped", "unavailable_no_torch"):
            continue
        dts = entry.get("data_types") or []
        if data_type_strict and dts and target_modality not in dts:
            continue
        out.append(name)
    return out


def _status_ok(entry: dict, allow_torch: bool) -> bool:
    """条目状态是否可进计划：shipped 恒可；unavailable_no_torch 仅显式
    torch 开关可；disabled_in_hospital 永不可。"""
    status = entry.get("status")
    if status == "shipped":
        return True
    if status == "unavailable_no_torch":
        return bool(allow_torch)
    return False


def _resolve_axis_score(entry: dict, sort_key: str) -> float | None:
    """优先级轴排序分：先读条目顶层字段（precision_rank / recall_rank），
    再读 benchmark_rank 字典（TSB_AD_overall 等）；都缺 → None（排最后）。"""
    v = entry.get(sort_key)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    br = entry.get("benchmark_rank") or {}
    v = br.get(sort_key)
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return None


def _order_candidate_names(
    kb: KnowledgeBase, names: Sequence[str], axis: dict, observed_shape: str = ""
) -> list[str]:
    """候选名 → 计划序：形态偏好（id 29 输入）优先，其余按优先级轴排序键
    （质量分降序、缺键排最后、同名按字典序 tie-break）确定性排序。"""
    unique: list[str] = []
    for n in names:
        if n and n not in unique:
            unique.append(n)
    pref = SHAPE_DETECTOR_PREFERENCE.get(observed_shape or "", ())
    head = [n for n in pref if n in unique]
    head_set = set(head)
    sort_key = str(axis.get("sort_key", "TSB_AD_overall"))

    def _key(name: str) -> tuple[float, str]:
        entry = kb.get_algorithm(name) or {}
        score = _resolve_axis_score(entry, sort_key)
        # 质量分越高越靠前：排序键取负；缺键用 999 哨兵排最后（kb._to_sort_key）
        return (-score if score is not None else 999.0, name)

    tail = sorted((n for n in unique if n not in head_set), key=_key)
    return head + tail


def _contamination_for(entry: dict) -> float:
    """污染度解析（照源 _with_contamination 语义：KB default_contamination
    显式入计划；条目缺省用 DEFAULT_CONTAMINATION）。"""
    v = entry.get("default_contamination")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    return DEFAULT_CONTAMINATION


def _torch_in_plan(names: Sequence[str], kb: KnowledgeBase) -> bool:
    return any((kb.get_algorithm(n) or {}).get("requires_torch") for n in names)


# --------------------------------------------------------------------------
# LLM 路由（照源 :585 _plan_via_llm 流程；prompt 构建/解析自建，
# 源 _llm.py 不在摘录内）
# --------------------------------------------------------------------------


def build_routing_prompt(kb_context: dict, top_k: int) -> str:
    """由受限 KB 上下文构建选型 prompt（自建；源 _llm.py 不在 github_ref
    摘录内，行为契约照源：受限上下文 + top_k + 闭合响应格式）。

    渲染是确定性的（json sort_keys、候选序即入参序），同一上下文两次构建
    逐字节一致，便于审计复跑。
    """
    top_k = max(1, int(top_k))
    profile_json = json.dumps(
        kb_context.get("task_profile", {}), ensure_ascii=False, sort_keys=True
    )
    lines: list[str] = [
        "你是分项用能异常检测系统的检测器选型协办。",
        f"任务：根据下方任务画像，从受限候选集中选出至多 {top_k} 个检测器，"
        "按优先级从高到低排序。",
        "纪律：只能从候选集名称中选取（大小写敏感）；越界选择会被拒绝并回落"
        "规则路由，绝不静默扩候选集。",
        "",
        "[任务画像]",
        profile_json,
        "",
        "[受限候选集]",
    ]
    for d in kb_context.get("available_detectors", []):
        parts = [f"- {d.get('name')}（类别：{d.get('category', 'unknown')}）"]
        if d.get("best_for"):
            parts.append(f"best_for: {d['best_for']}")
        if d.get("avoid_when"):
            parts.append(f"avoid_when: {d['avoid_when']}")
        if d.get("resolved_rank") is not None:
            parts.append(f"{d.get('resolved_rank_key')}={d.get('resolved_rank')}")
        if d.get("strengths"):
            parts.append("强项: " + "；".join(d["strengths"]))
        if d.get("weaknesses"):
            parts.append("弱项: " + "；".join(d["weaknesses"]))
        if d.get("requires_torch"):
            parts.append("需 torch（已显式启用）")
        lines.append(" | ".join(parts))
    lines += [
        "",
        "[响应格式（严格 JSON，不要输出任何额外文本）]",
        '{"detector_choices": ["<候选名1>", "<候选名2>"], '
        '"justifications": ["<一句话理由>", "<一句话理由>"]}',
        f"要求：detector_choices 按优先级排序、至多 {top_k} 项，名称必须取自"
        "上方候选集；justifications 与之平行，每项一句话。",
    ]
    return "\n".join(lines)


def parse_routing_response(
    response: str, kb: KnowledgeBase, top_k: int
) -> tuple[list[str], list[str]]:
    """解析模型选型响应为 (detector_choices, justifications)。

    校验分两层（照源纪律：ad_engine.py:599-611 注释——parse 只校验全局 KB，
    受限上下文校验在 :func:`_plan_via_llm` 内做）：

    1. 响应必须是合法 JSON：``{"detector_choices": [...], "justifications":
       [...]}``（也容忍裸数组）；非 JSON / 形状非法 / 空选择 →
       :class:`RoutingParseError`；
    2. 每个名称必须在 KB 有条目（大小写敏感）且非 ``disabled_in_hospital``，
       否则 :class:`RoutingParseError`。

    选择按出现顺序去重、截断到 ``top_k``；justifications 平行补齐/截断。
    """
    if not isinstance(response, str):
        raise RoutingParseError(
            f"模型响应必须是字符串，实为 {type(response).__name__}"
        )
    text = response.strip()
    if text.startswith("```"):
        # 容忍代码围栏包裹
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise RoutingParseError(f"模型响应不是合法 JSON：{exc}") from exc

    if isinstance(payload, dict):
        choices = payload.get("detector_choices")
        justifications_raw = payload.get("justifications") or []
    elif isinstance(payload, list):
        choices = payload
        justifications_raw = []
    else:
        raise RoutingParseError("模型响应顶层必须是 JSON object 或 array")

    if not isinstance(choices, list) or not choices:
        raise RoutingParseError("detector_choices 必须是非空数组")

    names: list[str] = []
    for item in choices:
        if not isinstance(item, str) or not item.strip():
            raise RoutingParseError(f"detector_choices 元素必须是非空字符串，实为 {item!r}")
        name = item.strip()
        algo = kb.get_algorithm(name)
        if algo is None:
            raise RoutingParseError(
                f"模型选择了知识库中不存在的检测器名 {name!r}（大小写敏感，"
                "必须与 KB 条目一致）"
            )
        if algo.get("status") == "disabled_in_hospital":
            raise RoutingParseError(
                f"模型选择了院内禁用检测器 {name!r}（status=disabled_in_hospital，"
                "永不可选）"
            )
        if name not in names:
            names.append(name)

    if isinstance(justifications_raw, list):
        just_list = [str(j) for j in justifications_raw]
    else:
        just_list = []
    just_list = (just_list + [""] * len(names))[: len(names)]
    return names[: max(1, int(top_k))], just_list


def _plan_via_llm(
    profile_dict: dict,
    priority: str,
    axis: dict,
    top_k: int,
    llm_client: Callable[[str], str],
    kb: KnowledgeBase,
    constraints: dict,
    exclude: set[str],
    exclude_hits: tuple[str, ...],
    exclude_reasons: dict[str, str],
    allow_torch: bool,
    observed_shape: str,
) -> DetectionPlan:
    """LLM 选型路径（照源 ``ad_engine.py:585 _plan_via_llm``）：

    get_kb_for_routing 建受限上下文 →（按优先级轴重排呈现序，候选名集合不变）
    → build_routing_prompt → llm_client(prompt) → parse_routing_response →
    **校验选择 ⊆ allowed 集合**，越界即抛 :class:`RoutingParseError`。
    """
    kb_constraints = {
        "exclude_detectors": sorted(exclude),
        "data_type_strict": bool(constraints.get("data_type_strict", True)),
    }
    kb_context = kb.get_kb_for_routing(
        profile_dict, top_k=top_k, constraints=kb_constraints,
        allow_torch_detectors=allow_torch,
    )
    # 呈现序按优先级轴（受限上下文纪律不变：allowed 名集合 = 过滤后候选全集）
    ordered_names = _order_candidate_names(
        kb, [d["name"] for d in kb_context["available_detectors"]], axis, observed_shape
    )
    by_name = {d["name"]: d for d in kb_context["available_detectors"]}
    kb_context["available_detectors"] = [by_name[n] for n in ordered_names]

    prompt = build_routing_prompt(kb_context, top_k=top_k)
    response = llm_client(prompt)
    detector_choices, justifications = parse_routing_response(response, kb, top_k=top_k)

    # 源 :599-611：LLM 输出不可信，解析后再用受限上下文（exclude_detectors +
    # data_type_strict + torch 纪律）校验；越界即拒，绝不静默扩候选集。
    allowed = {d["name"] for d in kb_context["available_detectors"]}
    blocked = [name for name in detector_choices if name not in allowed]
    if blocked:
        raise RoutingParseError(
            "LLM 选择越出受限候选集："
            f"{blocked!r}（allowed={sorted(allowed)}，"
            f"院内禁用清单={sorted(exclude) or '空'}）。按越界即拒纪律拒绝该选择。"
        )
    if not detector_choices:
        raise RoutingParseError("模型返回空选择，拒绝产出计划")

    primary = detector_choices[0]
    primary_entry = kb.get_algorithm(primary) or {}
    alternatives: list[dict] = []
    for i, det in enumerate(detector_choices[1:], start=1):
        alt_entry = kb.get_algorithm(det) or {}
        alternatives.append(
            {
                "detector_name": det,
                "contamination": _contamination_for(alt_entry),
                "reason": justifications[i] or "模型选择（llm_client）",
                "evidence": ["llm_routing"],
                "confidence": 0.5,
            }
        )

    torch_enabled = _torch_in_plan(detector_choices, kb)
    evidence: list[str] = ["llm_routing"]
    if torch_enabled:
        evidence.append("torch_detector_enabled")
    return DetectionPlan(
        detector_name=primary,
        contamination=_contamination_for(primary_entry),
        source=SOURCE_LLM,
        priority=priority,
        observed_shape=observed_shape,
        excluded=exclude_hits,
        exclude_reasons=dict(exclude_reasons),
        alternatives=tuple(alternatives),
        routing_mode=ROUTING_MODE_LLM,
        reason=justifications[0] or "模型选择（llm_client）",
        evidence=tuple(evidence),
        confidence=0.7,
        torch_enabled=torch_enabled,
    )


# --------------------------------------------------------------------------
# 规则路由（KB 默认序 + 优先级轴映射 + 禁用清单剔除）
# --------------------------------------------------------------------------


def _plan_via_rules(
    profile_dict: dict,
    priority: str,
    axis: dict,
    top_k: int,
    kb: KnowledgeBase,
    constraints: dict,
    exclude: set[str],
    exclude_hits: tuple[str, ...],
    exclude_reasons: dict[str, str],
    allow_torch: bool,
    observed_shape: str,
    llm_error: Exception | None = None,
) -> DetectionPlan:
    """规则路由路径：evaluate_rules 命中 → 过滤（KB 有条目 / 状态 / 模态
    严格 / 非排除）→ 形态偏好 + 优先级轴排序 → 取 top_k。

    无规则命中或命中全被剔除 → 回落 KB 默认序候选池
    （``get_kb_for_routing``，源 :291-319 兜底链语义的院内形态：兜底
    iforest / ecod 等通用检测器）。候选池仍为空 → ``ValueError`` 点名被
    排除项，不产出空计划。

    ``llm_error`` 非空表示本计划是 LLM 失败后的回落：``source='rule-fallback'``、
    ``routing_mode='rule-fallback'``、evidence 记原错误（照源 :255-273）。
    """
    data_type_strict = bool(constraints.get("data_type_strict", True))
    target_modality = str(profile_dict.get("data_type", "tabular"))

    matched = kb.evaluate_rules(profile_dict, priority)
    recs: list[dict] = []
    for r in matched:
        name = str(r.get("detector", ""))
        if not name:
            continue
        algo = kb.get_algorithm(name)
        if algo is None:  # 源 :283-284：KB 无条目直接跳过
            continue
        if name in exclude:  # 源 :287-288：硬排除（已在 exclude_hits 留痕）
            continue
        if not _status_ok(algo, allow_torch):
            continue
        dts = algo.get("data_types") or []
        if data_type_strict and dts and target_modality not in dts:
            continue
        recs.append(r)

    if recs:
        ordered_names = _order_candidate_names(
            kb, [str(r["detector"]) for r in recs], axis, observed_shape
        )
        rec_by_name = {str(r["detector"]): r for r in recs}
        chosen_names = ordered_names[:top_k]
        if llm_error is not None:
            source, mode = SOURCE_RULE_FALLBACK, ROUTING_MODE_RULE_FALLBACK
        else:
            source, mode = SOURCE_PRIORITY_AXIS, ROUTING_MODE_RULE
    else:
        # KB 默认序回落（源 :291-319）：候选池同样过模态严格 / 排除 / torch 过滤
        pool = kb.get_kb_for_routing(
            profile_dict,
            top_k=top_k,
            constraints={
                "exclude_detectors": sorted(exclude),
                "data_type_strict": data_type_strict,
            },
            allow_torch_detectors=allow_torch,
        )
        pool_names = [d["name"] for d in pool["available_detectors"]]
        if not pool_names:
            raise ValueError(
                "受限候选集为空：院内禁用清单命中 "
                f"{list(exclude_hits) or '空'}，或模态/torch 过滤后无可用检测器"
                f"（data_type={target_modality!r}，allow_torch_detectors={allow_torch}）。"
                "拒绝产出空计划。"
            )
        ordered_names = _order_candidate_names(kb, pool_names, axis, observed_shape)
        chosen_names = ordered_names[:top_k]
        if llm_error is not None:
            source, mode = SOURCE_RULE_FALLBACK, ROUTING_MODE_RULE_FALLBACK
        else:
            source, mode = SOURCE_KB_DEFAULT, ROUTING_MODE_RULE
        rec_by_name = {}

    torch_enabled = _torch_in_plan(chosen_names, kb)
    evidence: list[str] = []
    if recs:
        primary_rec = rec_by_name.get(chosen_names[0], {})
        evidence = list(primary_rec.get("_evidence") or [])
        reason = str(primary_rec.get("_reason", ""))
        confidence = float(primary_rec.get("confidence", 0.7))
    else:
        reason = "无路由规则命中：回落 KB 默认序（按优先级轴排序）"
        evidence = ["kb_default"]
        confidence = 0.5
    axis_marker = f"priority_axis:{priority}"
    if axis_marker not in evidence:
        evidence.append(axis_marker)
    if torch_enabled:
        evidence.append("torch_detector_enabled")
    if llm_error is not None:
        # evidence 记原错误（照源 :255-273 的回落纪律：降级不静默、可复核）
        evidence.append(
            f"llm_routing_failed:{type(llm_error).__name__}: {llm_error}"
        )

    alternatives: list[dict] = []
    for name in chosen_names[1:]:
        algo = kb.get_algorithm(name) or {}
        if recs:
            rec = rec_by_name.get(name, {})
            alt_reason = str(rec.get("_reason", reason))
            alt_conf = float(rec.get("confidence", 0.5))
            alt_evidence = list(rec.get("_evidence") or evidence)
        else:
            alt_reason = reason
            alt_conf = 0.5
            alt_evidence = list(evidence)
        alternatives.append(
            {
                "detector_name": name,
                "contamination": _contamination_for(algo),
                "reason": alt_reason,
                "evidence": alt_evidence,
                "confidence": alt_conf,
            }
        )

    return DetectionPlan(
        detector_name=chosen_names[0],
        contamination=_contamination_for(kb.get_algorithm(chosen_names[0]) or {}),
        source=source,
        priority=priority,
        observed_shape=observed_shape,
        excluded=exclude_hits,
        exclude_reasons=dict(exclude_reasons),
        alternatives=tuple(alternatives),
        routing_mode=mode,
        reason=reason,
        evidence=tuple(evidence),
        confidence=confidence,
        torch_enabled=torch_enabled,
    )


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------


def plan_detection(
    profile: Any,
    priority: str = "balanced",
    constraints: dict | None = None,
    top_k: int | None = None,
    llm_client: Callable[[str], str] | None = None,
    llm_strict: bool | None = None,
    allow_torch_detectors: bool = False,
    kb: KnowledgeBase | None = None,
    *,
    observed_shape: str = "",
) -> DetectionPlan:
    """选型主入口（签名形状照源 ``ad_engine.py:210 plan_detection``，院内
    扩展 ``allow_torch_detectors`` 与关键字 ``observed_shape``）。

    Parameters
    ----------
    profile : MeterProfile 或 dict
        id 22 画像（``to_dict()`` 含 data_type / seasonality / granularity /
        missing_rate / available_history_periods）。
    priority : str
        优先级档：``few_false_positive`` / ``few_false_negative`` /
        ``balanced``（KB ``priority_axes``；未知档抛 ``ValueError``）。
    constraints : dict 或 None
        ``{'exclude_detectors': [...], 'data_type_strict': bool}``；
        ``exclude_detectors`` 缺省时读 config.toml ``[priority]``。
    top_k : int 或 None
        计划检测器数（主 + 备）；缺省取优先级轴的 ``top_k``。
    llm_client : callable 或 None
        ``(prompt: str) -> str``（``ModelGateway.complete`` 形状）。给出时走
        受限上下文 LLM 路由；失败/越界回落规则路由（严格模式见下）。
    llm_strict : bool 或 None
        ``True`` 重抛 LLM 路由异常；``False`` 回落 + ``RuntimeWarning``；
        ``None`` 读环境变量 ``ENERGY_DETECT_LLM_STRICT``（``'1'`` 才重抛，
        照源 :260-266 语义）。显式形参优先。
    allow_torch_detectors : bool
        深度检测器显式开关（Task 8 step 3）：``True`` 时
        ``status='unavailable_no_torch'`` 的 ``time_series_od`` 进候选，且
        计划 ``torch_enabled=True`` 留痕；``disabled_in_hospital`` 条目任何
        情况下都不进候选。
    kb : KnowledgeBase 或 None
        缺省 ``load_kb()`` 读同目录 ``kb_data.json``。
    observed_shape : str
        id 29 形态（``classify_shape`` 产出）；非空时对应偏好检测器排前。

    Returns
    -------
    DetectionPlan
        冻结计划；落盘走 ``to_dict()``。

    Raises
    ------
    ValueError
        画像/优先级档非法；或计划自审（:func:`audit_plan`）问题列表非空；
        或候选集为空（点名被排除项）。
    RoutingParseError
        ``llm_strict=True``（或 ``ENERGY_DETECT_LLM_STRICT=1``）时模型响应
        非法或越界即重抛；缺省回落规则路由并 ``warnings.warn``
        ``RuntimeWarning``（照源 :255-273，任何降级都不静默）。
    """
    kb = kb if kb is not None else load_kb()
    profile_dict = _as_profile_dict(profile)

    if priority not in kb.priority_axes:
        raise ValueError(
            f"未知优先级档 {priority!r}：只支持 {sorted(kb.priority_axes)}"
            "（KB priority_axes）"
        )
    axis = kb.priority_axes[priority]
    if top_k is None:
        effective_top_k = max(1, int(axis.get("top_k", 3)))
    else:
        effective_top_k = max(1, int(top_k))

    constraints = dict(constraints or {})
    exclude, _exclude_origin = _resolve_exclusions(constraints)
    data_type_strict = bool(constraints.get("data_type_strict", True))
    target_modality = str(profile_dict.get("data_type", "tabular"))

    # 禁用清单剔除留痕：模态/torch 合格全集里命中排除清单的项（排序确定）
    universe = _eligible_universe(kb, target_modality, data_type_strict, allow_torch_detectors)
    exclude_hits = tuple(sorted(n for n in universe if n in exclude))
    exclude_reasons = {n: EXCLUDE_REASON_HOSPITAL_LIST for n in exclude_hits}

    llm_error: Exception | None = None
    plan: DetectionPlan | None = None
    if llm_client is not None:
        try:
            plan = _plan_via_llm(
                profile_dict, priority, axis, effective_top_k, llm_client, kb,
                constraints, exclude, exclude_hits, exclude_reasons,
                allow_torch_detectors, observed_shape,
            )
        except Exception as ex:  # noqa: BLE001 —— 照源 :259 捕获一切回落
            if llm_strict is None:
                strict = os.environ.get(LLM_STRICT_ENV) == "1"
            else:
                strict = bool(llm_strict)
            if strict:
                raise
            warnings.warn(
                f"plan_detection: llm_client routing failed "
                f"({type(ex).__name__}: {ex}); falling back to "
                "rule routing. Pass llm_strict=True (or set "
                f"{LLM_STRICT_ENV}=1) to re-raise.",
                RuntimeWarning,
                stacklevel=2,
            )
            llm_error = ex

    if plan is None:
        plan = _plan_via_rules(
            profile_dict, priority, axis, effective_top_k, kb, constraints,
            exclude, exclude_hits, exclude_reasons, allow_torch_detectors,
            observed_shape, llm_error=llm_error,
        )

    # 计划自审（Task 8 step 3）：问题列表非空 → 显式报错，不产出脏计划
    issues = audit_plan(plan, kb)
    if issues:
        raise ValueError("检测计划自审未通过，拒绝产出：" + "；".join(issues))
    return plan


# --------------------------------------------------------------------------
# 计划自审
# --------------------------------------------------------------------------


def audit_plan(plan: DetectionPlan, kb: KnowledgeBase) -> list[str]:
    """计划自审：返回问题列表（空 = 通过）。

    检查项（Task 8 step 3）：

    1. 主检测器与每个备选都在 KB 有条目（``get_algorithm`` 非 None）；
    2. 条目 ``status='shipped'``，或 ``requires_torch`` 且计划
       ``torch_enabled=True`` 留痕成立；``disabled_in_hospital`` 永不应出现；
    3. 模态匹配：条目 ``data_types`` 含 ``time_series``（本函数签名无画像
       入参，按院内主判定模态 time_series 校验——profile.py 已显式
       ``data_type='time_series'``）；
    4. ``contamination`` 为 (0,1) 内数值；
    5. ``priority`` / ``source`` / ``routing_mode`` 在合法枚举内。
    """
    issues: list[str] = []
    entries: list[tuple[str, str, Any]] = [
        ("主检测器", plan.detector_name, plan.contamination)
    ]
    for i, alt in enumerate(plan.alternatives):
        entries.append(
            (f"备选[{i}]", str(alt.get("detector_name", "")), alt.get("contamination"))
        )

    for role, name, contamination in entries:
        name = str(name).strip()
        if not name:
            issues.append(f"{role} detector_name 为空")
            continue
        algo = kb.get_algorithm(name)
        if algo is None:
            issues.append(f"{role} 检测器 {name!r} 在 KB 中无条目（get_algorithm=None）")
            continue
        status = algo.get("status")
        if status == "disabled_in_hospital":
            issues.append(
                f"{role} 检测器 {name!r} 是院内禁用项（status=disabled_in_hospital），"
                "永不应出现在计划里"
            )
        elif status != "shipped" and not (algo.get("requires_torch") and plan.torch_enabled):
            issues.append(
                f"{role} 检测器 {name!r} status={status!r} 不可用"
                "（须 status='shipped'，或 requires_torch 且 torch_enabled 留痕成立）"
            )
        dts = algo.get("data_types") or []
        if dts and "time_series" not in dts:
            issues.append(
                f"{role} 检测器 {name!r} data_types={dts!r} 不含 time_series"
                "（院内主判定模态）"
            )
        if (
            not isinstance(contamination, (int, float))
            or isinstance(contamination, bool)
            or not (0.0 < float(contamination) < 1.0)
        ):
            issues.append(f"{role} contamination={contamination!r} 非法（须为 (0,1) 内数值）")

    if plan.priority not in kb.priority_axes:
        issues.append(f"priority={plan.priority!r} 不在 KB priority_axes {sorted(kb.priority_axes)}")
    if plan.source not in VALID_SOURCES:
        issues.append(f"source={plan.source!r} 非法（合法：{list(VALID_SOURCES)}）")
    if plan.routing_mode not in VALID_ROUTING_MODES:
        issues.append(f"routing_mode={plan.routing_mode!r} 非法（合法：{list(VALID_ROUTING_MODES)}）")
    return issues


# --------------------------------------------------------------------------
# 配置侧辅助（Task 24：config.toml [priority] 的消费入口）
# --------------------------------------------------------------------------


def default_priority_from_config() -> str:
    """读 config.toml ``[priority].axis`` 作为缺省优先级档。

    返回原值；合法性（是否 KB 三档之一）由 :func:`plan_detection` 校验并
    显式报错——配置层不做 KB 耦合。
    """
    cfg = load_app_config()
    return str(cfg.priority.axis)


def hospital_exclude_list() -> list[str]:
    """读 config.toml ``[priority].exclude_detectors`` 院内禁用清单。"""
    cfg = load_app_config()
    return [str(x) for x in (cfg.priority.exclude_detectors or [])]


__all__ = [
    "DEFAULT_CONTAMINATION",
    "EXCLUDE_REASON_HOSPITAL_LIST",
    "LLM_STRICT_ENV",
    "ROUTING_MODE_LLM",
    "ROUTING_MODE_RULE",
    "ROUTING_MODE_RULE_FALLBACK",
    "RoutingParseError",
    "SOURCE_KB_DEFAULT",
    "SOURCE_LLM",
    "SOURCE_PRIORITY_AXIS",
    "SOURCE_RULE_FALLBACK",
    "DetectionPlan",
    "audit_plan",
    "build_routing_prompt",
    "default_priority_from_config",
    "hospital_exclude_list",
    "parse_routing_response",
    "plan_detection",
]