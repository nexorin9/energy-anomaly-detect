"""检测器知识库：院内最小 KB（Task 8 / 24）。

pyod 包院内离线不可安装（PyPI 不可达）。按 plan.md 风险预案退化为
「自建最小 KB + 复用 _ts_utils 语义」，但选型/越界即拒/解释三件套的
行为契约照旧，并用对照测试（tests/test_planning.py）守住。

源语义真源（``github_ref/pyod/`` 摘录，**只读证据，产品代码不 import**）：

- ``pyod/utils/ad_engine.py:346 get_kb_for_routing``：模态严格过滤
  （``data_type_strict`` 默认 ``True``，KB ``data_types`` 不含画像模态即
  剔除）+ ``exclude_detectors`` 硬排除 + 按模态基准排序键排序
  （time_series 模态排序键 ``TSB_AD_overall`` 优先，回落
  ``TSB_AD_overall_iforest`` / ``ADBench_overall``）；缺所有排序键的检测器
  以 ``999`` 哨兵排最后（:438-444、:463）。
- ``pyod/utils/_kb_router.py`` 全文：``evaluate_rules``（conditions AND、
  ``field=='priority'`` 读 priority 否则读 profile、缺字段不匹配、同检测器
  取最高 confidence、按 confidence 降序）/ ``rule_matches`` /
  ``eval_condition``（eq/lt/lte/gt/gte/in，未知算子 False）/ ``make_plan``
  闭合 schema / ``suggest_alternative``。
- ``pyod/utils/_detector_factory.py:22-42 _accepts_random_state``：只认显式
  签名参数，``**kwargs`` 吸收不算。本 KB 把结论固化为条目字段
  ``accepts_random_state``，id 10 检测器构建按此纪律注入种子。

与源的差异（均已在代码内注明）：

1. 源 KB 的 benchmark rank 是排名整数（越低越好、升序排）；本 KB 给的是
   0–1 质量分（**越高越好**）。:func:`_to_sort_key` 把质量分转为升序排序键
   （``-score``），缺键仍用源 ``999`` 哨兵排最后；排序算法形状与源
   ``sort(key=(rank, name))``（:463）一致，确定性不变。
2. torch 纪律：``status='unavailable_no_torch'``（如 ``time_series_od``）仅在
   显式 ``allow_torch_detectors=True`` 时进候选；``status='disabled_in_hospital'``
   （LSTMAD / AnomalyTransformer / SAND 等需 torch 的深度检测器）**永不**进
   任何候选集（:394 源只取 ``status='shipped'``，本实现是其院内超集）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

#: 缺排序键时的哨兵：升序排序下排最后（照源 ad_engine.py:444）
MISSING_RANK_SENTINEL = 999.0

#: 模态 → 基准排序键候选（照源 ad_engine.py:423-433；第一个非 None 值定排序键）
MODALITY_RANK_KEYS: dict[str, tuple[str, ...]] = {
    "tabular": ("ADBench_overall",),
    "time_series": ("TSB_AD_overall", "TSB_AD_overall_iforest", "ADBench_overall"),
    "timeseries": ("TSB_AD_overall", "TSB_AD_overall_iforest", "ADBench_overall"),
    "graph": ("BOND_deep", "BOND_overall", "ADBench_overall"),
    "text": ("NLP_ADBench_overall", "ADBench_overall"),
    "image": ("MVTec_overall", "ADBench_overall"),
    "synthetic": ("ADBench_overall",),
}

#: KB 条目必填字段（加载时校验，缺一名显式报错）
_REQUIRED_DETECTOR_FIELDS = ("name", "category", "data_types", "status")

#: 已知 status 取值（院内裁剪纪律；其余取值加载即报错）
KNOWN_STATUSES = ("shipped", "unavailable_no_torch", "disabled_in_hospital")


def _to_sort_key(score: Any) -> float:
    """0–1 质量分（越高越好）→ 升序排序键；缺键用 999 哨兵排最后。

    与源 ``_rank``（ad_engine.py:438-444）的差别仅在质量分取负：源 KB 是
    排名整数直接升序，本 KB 是质量分转升序键，「缺键排最后」语义不变。
    """
    if score is None:
        return MISSING_RANK_SENTINEL
    return -float(score)


class KnowledgeBase:
    """院内最小检测器知识库（kb_data.json 的内存形态）。

    用法::

        kb = load_kb()                      # 默认读同目录 kb_data.json
        kb.get_algorithm("iforest")         # 条目 dict 或 None
        kb.list_detectors(data_type="time_series", status="shipped")
        snapshot = kb.get_kb_for_routing(profile_dict, top_k=3,
                                         constraints={"exclude_detectors": [...]})
        recs = kb.evaluate_rules(profile_dict, "balanced")
    """

    def __init__(self, data: dict[str, Any], path: str | Path | None = None) -> None:
        if not isinstance(data, dict):
            raise ValueError(f"KB 数据必须是 dict，实为 {type(data).__name__}")
        version = data.get("version")
        if version != 1:
            raise ValueError(f"KB version 必须为 1，实为 {version!r}（{path}）")
        detectors = data.get("detectors")
        if not isinstance(detectors, list) or not detectors:
            raise ValueError(f"KB detectors 必须是非空列表（{path}）")

        self.path = Path(path) if path is not None else None
        self.version = int(version)
        self.detectors: list[dict[str, Any]] = [dict(d) for d in detectors]

        seen: set[str] = set()
        for entry in self.detectors:
            missing = [f for f in _REQUIRED_DETECTOR_FIELDS if f not in entry]
            if missing:
                raise ValueError(
                    f"KB 检测器条目缺字段 {missing}：{entry.get('name', '?')!r}（{path}）"
                )
            name = str(entry["name"])
            if name in seen:
                raise ValueError(f"KB 检测器名重复：{name!r}（{path}）")
            seen.add(name)
            status = entry.get("status")
            if status not in KNOWN_STATUSES:
                raise ValueError(
                    f"KB 检测器 {name!r} 的 status={status!r} 非法，"
                    f"只允许 {KNOWN_STATUSES}（{path}）"
                )

        self.priority_axes: dict[str, dict[str, Any]] = dict(data.get("priority_axes") or {})
        if not self.priority_axes:
            raise ValueError(f"KB priority_axes 缺失（{path}）")
        for axis_name, axis in self.priority_axes.items():
            if not isinstance(axis, dict) or "top_k" not in axis or "sort_key" not in axis:
                raise ValueError(f"优先级轴 {axis_name!r} 缺 top_k / sort_key（{path}）")

        # 源 evaluate_rules 读 kb.routing_rules.get('rules', [])（_kb_router.py:51）：
        # json 里是列表则包成 {'rules': [...]}，已是 dict 则原样。
        rules_raw = data.get("routing_rules") or []
        if isinstance(rules_raw, list):
            self.routing_rules: dict[str, Any] = {"rules": rules_raw}
        elif isinstance(rules_raw, dict):
            self.routing_rules = rules_raw
        else:
            raise ValueError(f"KB routing_rules 必须是列表或表（{path}）")

    # ------------------------------------------------------------------ 查询

    def get_algorithm(self, name: str) -> dict[str, Any] | None:
        """按名取条目（大小写敏感，返回副本防外部改动）；无条目返回 None。"""
        for entry in self.detectors:
            if entry.get("name") == name:
                return dict(entry)
        return None

    def list_detectors(
        self, data_type: str | None = None, status: str | None = None
    ) -> list[dict[str, Any]]:
        """列检测器条目（副本）。``data_type`` 按条目 ``data_types`` 包含过滤；
        ``status`` 精确匹配（源调用形状 ``list_detectors(data_type=None,
        status='shipped')``，ad_engine.py:394）。"""
        out: list[dict[str, Any]] = []
        for entry in self.detectors:
            if status is not None and entry.get("status") != status:
                continue
            if data_type is not None and data_type not in (entry.get("data_types") or []):
                continue
            out.append(dict(entry))
        return out

    # ------------------------------------------------------------------ 受限候选集（源 :346 语义）

    def get_kb_for_routing(
        self,
        profile: dict,
        top_k: int = 3,
        constraints: dict | None = None,
        *,
        allow_torch_detectors: bool = False,
    ) -> dict:
        """返回调用方驱动（LLM agent / 规则路由）选型用的结构化 KB 快照。

        照源 ``ad_engine.py:346 get_kb_for_routing`` 语义：

        - ``exclude_detectors`` 硬排除（:390、:398-399）；
        - ``data_type_strict`` 默认 ``True``：条目 ``data_types`` 不含画像
          ``data_type`` 即剔除（:391、:400-403）；
        - 模态排序键候选表 :data:`MODALITY_RANK_KEYS`（:423-433），第一个
          非 None 值定排序键；缺所有键以 :data:`MISSING_RANK_SENTINEL`
          排最后（:438-444）；
        - ``sort(key=(rank, name))`` 升序确定性排序（:463）；
        - 每条目标注 ``resolved_rank`` / ``resolved_rank_key``（:446-461）。

        院内扩展（文档化差异）：关键字参数 ``allow_torch_detectors``（默认
        ``False``）控制 ``status='unavailable_no_torch'`` 条目是否进候选；
        ``status='disabled_in_hospital'`` 永不进候选。纯函数：不改状态、
        不调模型。

        Raises
        ------
        ValueError
            ``profile`` 不是 dict。
        """
        if not isinstance(profile, dict):
            raise ValueError("profile must be a dict from profile_data() / MeterProfile.to_dict()")
        top_k = max(1, int(top_k))
        constraints = constraints or {}
        exclude = {str(x) for x in (constraints.get("exclude_detectors") or [])}
        data_type_strict = bool(constraints.get("data_type_strict", True))
        target_modality = str(profile.get("data_type", "tabular"))

        available: list[dict[str, Any]] = []
        for entry in self.detectors:
            name = str(entry.get("name"))
            status = entry.get("status")
            # 源 :394 只取 shipped；院内 torch 纪律：unavailable_no_torch
            # 仅显式开关进候选，disabled_in_hospital 永不进。
            if status == "unavailable_no_torch" and not allow_torch_detectors:
                continue
            if status != "shipped" and status != "unavailable_no_torch":
                continue
            if name in exclude:
                continue
            dts = entry.get("data_types") or []
            modality_match = (target_modality in dts) if dts else True
            if data_type_strict and not modality_match:
                continue
            complexity = entry.get("complexity") or {}
            available.append(
                {
                    "name": name,
                    "category": entry.get("category", "unknown"),
                    "complexity_time": complexity.get("time"),
                    "complexity_space": complexity.get("space"),
                    "strengths": entry.get("strengths") or [],
                    "weaknesses": entry.get("weaknesses") or [],
                    "best_for": entry.get("best_for"),
                    "avoid_when": entry.get("avoid_when"),
                    "benchmark_rank": entry.get("benchmark_rank") or {},
                    "precision_rank": entry.get("precision_rank"),
                    "recall_rank": entry.get("recall_rank"),
                    "requires_torch": bool(entry.get("requires_torch", False)),
                    "modality_match": modality_match,
                }
            )

        rank_key_candidates = list(
            MODALITY_RANK_KEYS.get(
                target_modality.lower(),
                (f"{target_modality.title()}_overall", "ADBench_overall"),
            )
        )

        def _rank(d: dict[str, Any]) -> float:
            br = d.get("benchmark_rank") or {}
            for k in rank_key_candidates:
                v = br.get(k)
                if v is not None:
                    return _to_sort_key(v)
            return _to_sort_key(None)

        # 源 :446-461：把解析出的 (rank, rank_key) 标注到每条，下游渲染
        # prompt 时无需重做查找。这里标注的是质量分原值（resolved_rank）。
        for d in available:
            br = d.get("benchmark_rank") or {}
            resolved = None
            resolved_key = None
            for k in rank_key_candidates:
                v = br.get(k)
                if v is not None:
                    resolved = v
                    resolved_key = k
                    break
            d["resolved_rank"] = resolved
            d["resolved_rank_key"] = resolved_key

        available.sort(key=lambda d: (_rank(d), d["name"]))

        profile_safe = {k: v for k, v in profile.items() if k != "data"}
        return {
            "task_profile": profile_safe,
            "available_detectors": available,
            "top_k_requested": top_k,
            "response_format_hint": (
                "To commit your selection, return strict JSON "
                "{\"detector_choices\": [\"name1\", ...], \"justifications\": "
                "[\"why1\", ...]} with names taken case-sensitively from "
                f"available_detectors[*].name, ordered by priority, at most "
                f"{top_k} entries. Out-of-set selections are rejected."
            ),
            "n_available": len(available),
        }

    # ------------------------------------------------------------------ 规则路由（源 _kb_router.py 语义）

    def evaluate_rules(self, profile: dict, priority: str) -> list[dict]:
        """:func:`evaluate_rules` 的方法形态（契约面）；委托模块函数。"""
        return evaluate_rules(profile, priority, self)

    def suggest_alternative(
        self, result: dict, make_plan_fn: Callable[..., dict]
    ) -> dict:
        """:func:`suggest_alternative` 的方法形态（契约面）。"""
        return suggest_alternative(result, self, make_plan_fn)


# --------------------------------------------------------------------------
# 模块级规则引擎（照 _kb_router.py 逐段移植；kb 作显式参数，与源同形状）
# --------------------------------------------------------------------------


def evaluate_rules(profile: dict, priority: str, kb: KnowledgeBase) -> list[dict]:
    """对数据画像评估 KB 路由规则（照 ``_kb_router.py:19 evaluate_rules``）。

    遍历 ``kb.routing_rules['rules']``：每条规则条件全部命中（AND）即把该
    规则的 ``reason`` / ``evidence`` 以私有键 ``_reason`` / ``_evidence``
    附到每条推荐上；同一检测器出现在多条命中规则时保留 ``confidence``
    最高的推荐；最终按 ``confidence`` 降序。无规则命中返回空列表。
    """
    rules = kb.routing_rules.get("rules", [])
    all_recs: list[dict] = []
    for rule in rules:
        if rule_matches(rule, profile, priority):
            reason = rule.get("reason", "")
            evidence = rule.get("evidence", [])
            for rec in rule.get("recommendations", []):
                enriched = dict(rec)
                enriched["_reason"] = reason
                enriched["_evidence"] = evidence
                all_recs.append(enriched)

    seen: dict[str, dict] = {}
    for rec in all_recs:
        name = rec["detector"]
        if name not in seen or rec.get("confidence", 0) > seen[name].get("confidence", 0):
            seen[name] = rec
    return sorted(seen.values(), key=lambda r: r.get("confidence", 0), reverse=True)


def rule_matches(rule: dict, profile: dict, priority: str) -> bool:
    """规则条件全命中才匹配（照 ``_kb_router.py:75 rule_matches``）。

    ``conditions`` 是逻辑 AND；条件的 ``field`` 为 ``'priority'`` 时读
    ``priority``，否则读 ``profile``；**画像缺该字段即不匹配**（源 :109-110
    ``actual is None → False``）。
    """
    for cond in rule.get("conditions", []):
        field = cond["field"]
        op = cond["op"]
        value = cond["value"]
        if field == "priority":
            actual: Any = priority
        else:
            actual = profile.get(field)
        if actual is None:
            return False
        if not eval_condition(actual, op, value):
            return False
    return True


def eval_condition(actual: Any, op: str, value: Any) -> bool:
    """单条件判定（照 ``_kb_router.py:116 eval_condition``）。

    支持 ``eq`` / ``lt`` / ``lte`` / ``gt`` / ``gte``（数值比较先 ``float``
    强转）与 ``in``（成员测试）；未知算子一律 ``False``。
    """
    if op == "eq":
        return actual == value
    if op == "lt":
        return float(actual) < float(value)
    if op == "lte":
        return float(actual) <= float(value)
    if op == "gt":
        return float(actual) > float(value)
    if op == "gte":
        return float(actual) >= float(value)
    if op == "in":
        return actual in value
    return False


def make_plan_dict(
    detector_name: str,
    params: dict | None = None,
    reason: str = "",
    evidence: list | None = None,
    confidence: float = 0.5,
    alternatives: list | None = None,
    note: str | None = None,
) -> dict:
    """闭合 schema 的 DetectionPlan dict（照 ``_kb_router.py:156 make_plan``）。

    下游可靠键 ``detector_name`` / ``params`` / ``reason`` / ``evidence`` /
    ``confidence`` / ``alternatives`` 恒在；``preset`` / ``note`` 仅非空时
    加入。产品主路径的计划载体是 :class:`energy_detect.engine.planning.
    DetectionPlan` dataclass；本函数保留源闭合 schema 形状供对照与旁路使用。
    """
    plan: dict[str, Any] = {
        "detector_name": detector_name,
        "params": params or {},
        "reason": reason,
        "evidence": evidence or [],
        "confidence": confidence,
        "alternatives": alternatives or [],
    }
    if note:
        plan["note"] = note
    return plan


def suggest_alternative(
    result: dict, kb: KnowledgeBase, make_plan_fn: Callable[..., dict]
) -> dict:
    """给出与当前检测器不同的替代计划（照 ``_kb_router.py:218``）。

    解析顺序：1) 当前计划 ``alternatives`` 里首个不同名条目；2) 院内兜底链
    （``iforest`` → ``ecod`` → ``kshape`` → ``matrix_profile`` →
    ``spectral_residual``，源链是 IForest/ECOD/KNN/... 的类名，这里换成本
    KB 条目名）中首个非当前且 ``status='shipped'`` 者；3) 末位兜底
    ``iforest``（与源同形状：末位兜底不复查排除清单，调用方须先过受限
    候选集纪律）。
    """
    current = result["plan"].get("detector_name", "")
    alternatives = result["plan"].get("alternatives", [])
    for alt in alternatives:
        if alt.get("detector_name") and alt["detector_name"] != current:
            return alt

    fallback_order = [
        "iforest",
        "ecod",
        "kshape",
        "matrix_profile",
        "spectral_residual",
    ]
    for name in fallback_order:
        if name != current:
            algo = kb.get_algorithm(name)
            if algo and algo.get("status") == "shipped":
                return make_plan_fn(
                    detector_name=name,
                    params={},
                    reason="Alternative to %s" % current,
                    evidence=[],
                    confidence=0.6,
                )

    return make_plan_fn(
        detector_name="iforest",
        params={},
        reason="Default fallback",
        evidence=[],
        confidence=0.5,
    )


# --------------------------------------------------------------------------
# 加载
# --------------------------------------------------------------------------


def load_kb(path: str | Path | None = None) -> KnowledgeBase:
    """读 KB json 并构造 :class:`KnowledgeBase`。

    ``path`` 缺省读同目录 ``kb_data.json``。文件缺失 / JSON 非法 / 字段
    不合契约都显式报错（不静默用空 KB）。
    """
    kb_path = Path(path) if path is not None else Path(__file__).resolve().parent / "kb_data.json"
    if not kb_path.exists():
        raise FileNotFoundError(f"检测器知识库文件不存在：{kb_path}")
    try:
        with kb_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise ValueError(f"检测器知识库不是合法 JSON（{kb_path}）：{exc}") from exc
    return KnowledgeBase(data, path=kb_path)


__all__ = [
    "MISSING_RANK_SENTINEL",
    "MODALITY_RANK_KEYS",
    "KnowledgeBase",
    "eval_condition",
    "evaluate_rules",
    "load_kb",
    "make_plan_dict",
    "rule_matches",
    "suggest_alternative",
]