"""判定内核第一版 + 金标准对拍（Task 11）。

组装「画像 → 计划 → 执行 → 解释 → 坏表分流 → 拒判 → 三态结论
（正常 / 异常 / 不可判定）」，结果映射到院内三元组
``(meter_id, period, 窗口)``。这是本轮「判得对」的证明点：在
``tests/gold/`` 金标准上对拍，产出 ``reports/gold-matrix.md`` 与
``reports/gold-matrix.json``，含 precision / recall / 拒判率三个数与
误报漏报行号。

**判定顺序（纪律，与 spec 规则号对应）**：

1. 实体未绑定 → 拒判 ``entity_unbound``（不猜不合并）；
2. 画像缺失率超阈 → 拒判 ``missing_rate_exceeded``（R9：跳过本表——
   数据不足时连坏表判据都不应硬跑）；
3. 坏表分流 → ``known_fault``（R10：恒值/零值率/跳变/倍率错配/换表阶跃
   走「已知异常·挂账」，**不进待核查队列**）；计划停用（status=stopped）
   → ``normal`` 带 ``planned_shutdown`` 标记（R3 区分：不判故障不判异常）；
4. 基线不足 → 拒判 ``baseline_insufficient``（R7：<6 期不产出偏离倍数）；
5. 口径不明 → 拒判 ``caliber_ambiguous``（R2：倍率不自洽或平台读数冲突）；
6. 偏离阈值 → ``anomaly``（异常候选，进待核查队列）/ ``normal``。

检测器管线（plan → windows → run → consensus → quality → explain）对
可评估用例**全跑并写审计链**（profile / plan / scores / threshold /
contributing_features / 证据行），但异常/正常由规则基线驱动，检测器只供
``confidence``（低可信标 ``low_confidence`` 进人工复核而不硬判）与
``anomaly_type`` 精化——保证金标准对拍的确定性。

门槛写死在 spec.md：**precision ≥ 0.90、recall ≥ 0.60、拒判率 ≥ 5%**。
若未达标，在 proof 中如实记录实测值与差距原因，不得靠调参掩盖。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from ..engine.baseline import compute_baseline, compute_bucket_baseline
from ..engine.binding import bind_entity, check_multiplier_consistency
from ..engine.consensus import adjust_contamination, vote
from ..engine.detectors import run_plan
from ..engine.explain import explain_window
from ..engine.planning import audit_plan, plan_detection
from ..engine.profile import profile_meter
from ..engine.quality import compute_quality
from ..engine.shapes import classify_shape, route_after_shape
from ..engine.windows import sliding_windows, window_params_for
from ..ledger import Ledger
from ..models import (
    CN_TZ,
    BuildingSchedule,
    EvidenceRow,
    MeterChange,
    MeterReading,
    PastConclusion,
    Verdict,
)
from . import meter_fault as _meter_fault
from .abstain import ABSTAIN_EXPLANATIONS, evaluate_abstain

#: 三态结论 + 坏表挂账（金标准词表，与 tests/gold 逐字一致）
OUTCOME_ANOMALY = "anomaly"
OUTCOME_NORMAL = "normal"
OUTCOME_ABSTAINED = "abstained"
OUTCOME_KNOWN_FAULT = "known_fault"
OUTCOMES = (OUTCOME_ANOMALY, OUTCOME_NORMAL, OUTCOME_ABSTAINED, OUTCOME_KNOWN_FAULT)

#: 平台读数冲突阈值（>5% 即口径冲突，plan.md「两者不一致时差异本身进口径不明」）
PLATFORM_CONFLICT_TOL = 0.05

_PROJECT_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class KernelAssessment:
    """一块表计在一期上的内核评估结果。"""

    meter_id: str
    period: str
    building_code: str
    dept_code: str
    energy_type: str
    unit: str
    outcome: str
    dev_ratio: float | None = None
    direction: str = ""
    anomaly_type: str = ""
    shape: str = ""
    confidence: str = ""
    abstain_reason: str = ""
    abstain_explanation: str = ""
    fault_type: str = ""
    fault_evidence: str = ""
    detector_plan: dict[str, Any] | None = None
    scores: dict[str, Any] = field(default_factory=dict)
    threshold: float = 0.30
    contributions: tuple[Any, ...] = ()
    evidence_rows: tuple[EvidenceRow, ...] = ()
    past_conclusion: str = ""
    source_row: int = 0
    quality: Any = None
    consensus: Any = None
    basis: str = ""
    flags: tuple[str, ...] = ()
    audit: dict[str, Any] = field(default_factory=dict)

    def to_verdict(self) -> Verdict:
        """转台账 Verdict（outcome/shape/detector_plan/confidence 等字段直映）。"""
        read_ts = datetime.now(CN_TZ)
        return Verdict(
            meter_id=self.meter_id,
            building_code=self.building_code,
            dept_code=self.dept_code,
            energy_type=self.energy_type,
            unit=self.unit,
            period=self.period,
            read_ts=read_ts,
            current_value=0.0,
            baseline_mean=0.0,
            baseline_periods=(),
            dev_ratio=self.dev_ratio or 0.0,
            dev_pct=(self.dev_ratio or 0.0) * 100.0,
            direction=self.direction or "unknown",
            threshold=self.threshold,
            detector_name=(self.detector_plan or {}).get("detector_name", ""),
            source_row=self.source_row,
            evidence_rows=self.evidence_rows,
            flags=self.flags,
            shape=self.shape,
            outcome=self.outcome,
            abstain_reason=self.abstain_reason,
            detector_plan=self.detector_plan,
            confidence=self.confidence,
            past_conclusion=self.past_conclusion,
        )


def _derive_anomaly_type(shape: str, direction: str) -> str:
    """形态 + 方向 → 金标准 anomaly_type 词表。"""
    if shape == "step":
        return "step_up" if direction == "high" else "step_down"
    if shape in ("drift", "spike", "outlier_cluster"):
        return shape
    return "deviation_high" if direction == "high" else "deviation_low"


def assess_case(
    readings: Sequence[MeterReading],
    *,
    schedules: Sequence[BuildingSchedule] = (),
    changes: Sequence[MeterChange] = (),
    holiday_dates: frozenset[str] = frozenset(),
    platform_period_value: float | None = None,
    unbound_reason: str = "",
    bound: bool = True,
    threshold: float = 0.30,
    min_periods: int = 6,
    missing_rate_max: float = 0.30,
    priority: str = "balanced",
    ledger: Ledger | None = None,
    seed: int = 42,
    grid_periods: int | None = None,
    allow_torch: bool = False,
) -> KernelAssessment:
    """对一块表计的一期读数跑判定内核。

    ``readings`` 为该表计全部读数（历史 + 本期，按 read_ts 升序）。
    实体未绑定用例（金标准 GOLD-060/061 样式：meter_id 为空或一表多号）
    由调用方置 ``unbound_reason`` / ``bound=False`` 短路（MeterReading
    模型拒空编号，脏行在构造读数之前就被绑定检查拦下）。
    """
    ordered = sorted(readings, key=lambda r: r.read_ts)

    # -- 0. 实体未绑定（短路：不出判定，不猜不合并） -------------------------
    if not bound or unbound_reason:
        return _short_circuit_abstain(
            ordered, "entity_unbound", detail=unbound_reason or "编号缺失",
            threshold=threshold, ledger=ledger,
        )
    if ordered:
        binding = bind_entity(list(ordered))
        if not binding.bound:
            return _short_circuit_abstain(
                ordered, "entity_unbound", detail=binding.reason,
                threshold=threshold, ledger=ledger,
            )
    else:
        return _short_circuit_abstain(
            ordered, "entity_unbound", detail="无读数",
            threshold=threshold, ledger=ledger,
        )

    current = ordered[-1]
    history = ordered[:-1]
    meter_id, period = current.meter_id, current.period

    # -- 1. 画像 + 缺失率（R9：跳过本表） ------------------------------------
    profile = profile_meter(list(ordered), missing_rate_max=missing_rate_max,
                            grid_periods=grid_periods)
    if profile.insufficient:
        return _short_circuit_abstain(
            ordered, "missing_rate_exceeded",
            detail=f"缺失率 {profile.missing_rate:.1%} > {missing_rate_max:.0%}",
            threshold=threshold, ledger=ledger, profile=profile,
        )

    # -- 2. 坏表分流（R10）+ 计划停用区分（R3） ------------------------------
    fault = _meter_fault.detect_faults(list(ordered), changes=list(changes))
    if fault.is_fault:
        return _assessment(
            ordered, outcome=OUTCOME_KNOWN_FAULT, threshold=threshold,
            fault_type=fault.fault_type, fault_evidence=fault.evidence,
            profile=profile, ledger=ledger,
            flags=("meter_fault",),
        )
    if current.status == "stopped" or (fault.evidence and "停用" in fault.evidence):
        return _assessment(
            ordered, outcome=OUTCOME_NORMAL, threshold=threshold,
            profile=profile, ledger=ledger,
            flags=("planned_shutdown",),
            fault_evidence=fault.evidence,
        )

    # -- 3. 基线（R7：不足拒判；桶不足回退总体均值并留痕） -------------------
    bb = compute_bucket_baseline(list(history), current, list(schedules),
                                 holiday_dates=holiday_dates, min_periods=min_periods)
    basis = bb.basis if bb.usable else ""
    if bb.usable and bb.expected and bb.expected > 0:
        baseline_mean, baseline_spread = bb.expected, bb.spread
        basis = bb.basis
    else:
        ob = compute_baseline(list(history), current, threshold=threshold,
                              min_history=min_periods)
        if not ob.enough_history or ob.baseline_mean <= 0:
            return _short_circuit_abstain(
                ordered, "baseline_insufficient",
                detail=ob.reason or "基线不足",
                threshold=threshold, ledger=ledger, profile=profile,
            )
        values = [r.period_value for r in history]
        mean = ob.baseline_mean
        var = sum((v - mean) ** 2 for v in values) / max(1, len(values) - 1)
        baseline_mean, baseline_spread = mean, var ** 0.5
        basis = "overall-fallback"

    # -- 4. 口径（R2：倍率不自洽 / 平台读数冲突） ----------------------------
    multiplier_ok = all(
        check_multiplier_consistency(p, c) for p, c in zip(ordered, ordered[1:])
    )
    platform_conflict = False
    if platform_period_value is not None and current.period_value > 0:
        platform_conflict = (
            abs(platform_period_value - current.period_value) / current.period_value
            > PLATFORM_CONFLICT_TOL
        )
    abstain = evaluate_abstain(
        history_periods=profile.available_history_periods,
        missing_rate=profile.missing_rate,
        bound=True,
        multiplier_ok=multiplier_ok,
        platform_conflict=platform_conflict,
        min_periods=min_periods,
        missing_rate_max=missing_rate_max,
    )
    if abstain.abstain:
        return _short_circuit_abstain(
            ordered, abstain.reason, detail=abstain.explanation,
            threshold=threshold, ledger=ledger, profile=profile,
            baseline_mean=baseline_mean,
        )

    # -- 5. 形态 + 偏离 ------------------------------------------------------
    # 形态判别用**全序列**（阶跃/漂移是整段模式，尾窗太短会把 step 误判成
    # none/deviation；spike 的「恰 1 点偏离」也依赖全序列的其余点贴近基线）。
    all_values = [r.period_value for r in ordered]
    shape_result = classify_shape(all_values, baseline_mean, baseline_spread)
    has_change_record = bool(changes)
    route = route_after_shape(shape_result, has_change_record)
    dev_ratio = (current.period_value - baseline_mean) / baseline_mean
    direction = "high" if dev_ratio > 0 else ("low" if dev_ratio < 0 else "")
    anomaly_type = _derive_anomaly_type(shape_result.shape, direction)

    # -- 6. 检测器管线（plan → windows → run → consensus → quality → explain）
    plan_dict, scores_summary, cons, quality, explanations, contamination_notes = (
        _run_detector_pipeline(
            ordered, history, profile, shape_result.shape, changes,
            threshold=threshold, priority=priority, seed=seed,
            baseline_mean=baseline_mean, baseline_spread=baseline_spread,
            allow_torch=allow_torch, ledger=ledger, meter_id=meter_id, period=period,
        )
    )

    # -- 7. 三态结论：规则基线驱动，检测器供 confidence ----------------------
    confidence = "normal"
    if quality is not None and getattr(quality, "low_confidence", False):
        confidence = "low_confidence"
    outcome = OUTCOME_ANOMALY if abs(dev_ratio) > threshold else OUTCOME_NORMAL
    flags: list[str] = []
    if route == "change_check":
        flags.append("change_record_present")  # 阶跃且有换表记录：人工优先核对换表台账
    if confidence == "low_confidence":
        flags.append("low_confidence")

    # -- 8. 往次结论带出（id 38）+ 污染度回调（id 31，不静默） ---------------
    past_text = ""
    past: PastConclusion | None = None
    if ledger is not None:
        past = ledger.latest_conclusion(meter_id, anomaly_type=anomaly_type)
        if past is not None:
            past_text = (
                f"上次核查（{past.checked_at.strftime('%Y-%m-%d')}，{past.checked_by}）："
                f"{past.conclusion}"
            )

    assessment = _assessment(
        ordered, outcome=outcome, threshold=threshold,
        dev_ratio=dev_ratio, direction=direction, anomaly_type=anomaly_type,
        shape=shape_result.shape, confidence=confidence,
        detector_plan=plan_dict, scores=scores_summary,
        contributions=explanations[0].contributing_features if explanations else (),
        evidence_rows=explanations[0].evidence_rows if explanations else _fallback_evidence(ordered, baseline_mean),
        past_conclusion=past_text,
        profile=profile, ledger=ledger, basis=basis,
        flags=tuple(flags), quality=quality, consensus=cons,
        extra_audit={"contamination_adjustments": contamination_notes,
                     "shape_route": route, "shape_detail": shape_result.detail},
    )
    return assessment


# ---------------------------------------------------------------------------
# 内部：检测器管线
# ---------------------------------------------------------------------------

def _run_detector_pipeline(
    ordered: list[MeterReading],
    history: list[MeterReading],
    profile: Any,
    shape: str,
    changes: list[MeterChange],
    *,
    threshold: float,
    priority: str,
    seed: int,
    baseline_mean: float,
    baseline_spread: float,
    allow_torch: bool,
    ledger: Ledger | None,
    meter_id: str,
    period: str,
):
    """跑 plan → windows → run → consensus → quality → explain，返回各段产物。"""
    from ..engine.kb import load_kb

    kb = load_kb()
    plan = plan_detection(
        profile.to_dict(), priority=priority, observed_shape=shape,
        allow_torch_detectors=allow_torch, kb=kb,
    )
    # 计划自审（问题列表非空时 plan_detection 已抛 ValueError；此处双保险）
    problems = audit_plan(plan, kb)
    if problems:
        raise ValueError(f"检测计划自审未通过：{problems}")

    plan_dict = plan.to_dict()

    # 污染度回调（id 31：按往次现场结论调整，调整记录进审计不静默）
    contamination_notes: list[str] = []
    if ledger is not None:
        past_list = [ledger.latest_conclusion(meter_id)]
        past_list = [p for p in past_list if p is not None]
        if past_list:
            adjusted, notes = adjust_contamination(plan.contamination, past_list)
            if notes:
                contamination_notes = notes
                plan_dict = dict(plan_dict)
                plan_dict["contamination"] = adjusted

    window_size, step = window_params_for(profile.granularity)
    change_boundaries = [c.change_date for c in changes]
    windows, dropped = sliding_windows(
        ordered, window_size, step, change_boundaries=change_boundaries or None
    )

    scores_summary: dict[str, Any] = {
        "windows": len(windows),
        "dropped_cross_boundary": dropped,
        "detectors": {},
    }
    results = run_plan(plan_dict, windows, seed=seed, allow_torch=allow_torch)
    successful = [r for r in results if not r.failed]
    for r in results:
        scores_summary["detectors"][r.detector_name] = {
            "failed": r.failed,
            "error": r.error,
            "threshold": r.threshold,
            "n_flagged": sum(1 for x in r.labels if x == 1),
            "max_score": max(r.window_scores) if r.window_scores else None,
        }

    cons = None
    quality = None
    if windows and successful:
        per_detector_flagged = [
            tuple(i for i, lab in enumerate(r.labels) if lab == 1) for r in successful
        ]
        cons = vote(per_detector_flagged, n_windows=len(windows))
        scores_seq = list(cons.scores)
        labels_seq = [1 if i in cons.flagged else 0 for i in range(len(windows))]
        quality = compute_quality(
            scores_seq, labels_seq, [list(r.window_scores) for r in successful]
        )

    explanations = []
    if windows and successful and cons is not None:
        target_idx = None
        if cons.flagged:
            target_idx = cons.flagged[0]
        elif cons.weak_signal:
            target_idx = cons.weak_signal[0]
        if target_idx is not None:
            w = windows[target_idx]
            r0 = successful[0]
            score = r0.window_scores[target_idx] if target_idx < len(r0.window_scores) else 0.0
            explanations.append(
                explain_window(
                    meter_id, period, w, baseline_mean, baseline_spread,
                    score, r0.threshold,
                    [r.period_value for r in history], ordered,
                    all_scores=[s for r in successful for s in r.window_scores],
                )
            )

    return plan_dict, scores_summary, cons, quality, explanations, contamination_notes


def _fallback_evidence(ordered: list[MeterReading], baseline_mean: float) -> tuple[EvidenceRow, ...]:
    """检测器未给解释时的兜底证据行：往期各期 + 本期，source_row 可点回。"""
    rows: list[EvidenceRow] = []
    for r in ordered:
        rows.append(
            EvidenceRow(ts=r.read_ts, value=r.period_value, baseline=baseline_mean,
                        z=None, source_row=r.source_row)
        )
    return tuple(rows)


# ---------------------------------------------------------------------------
# 内部：短路产物
# ---------------------------------------------------------------------------

def _short_circuit_abstain(
    ordered: list[MeterReading], reason: str, *, detail: str,
    threshold: float, ledger: Ledger | None, profile: Any = None,
    baseline_mean: float | None = None,
) -> KernelAssessment:
    """拒判短路：不进待核查队列、不进坏表挂账，只进「不可判定」清单并留审计。"""
    current = ordered[-1] if ordered else None
    assessment = KernelAssessment(
        meter_id=current.meter_id if current else "",
        period=current.period if current else "",
        building_code=current.building_code if current else "",
        dept_code=current.dept_code if current else "",
        energy_type=current.energy_type if current else "",
        unit=current.unit if current else "",
        outcome=OUTCOME_ABSTAINED,
        abstain_reason=reason,
        abstain_explanation=ABSTAIN_EXPLANATIONS.get(reason, detail),
        threshold=threshold,
        source_row=current.source_row if current else 0,
        evidence_rows=_fallback_evidence(ordered, baseline_mean or 0.0) if ordered else (),
        audit={"stage": "abstain_short_circuit", "reason": reason, "detail": detail},
    )
    _write_verdict_audit(ledger, assessment, profile=profile)
    return assessment


def _assessment(
    ordered: list[MeterReading], *, outcome: str, threshold: float,
    dev_ratio: float | None = None, direction: str = "", anomaly_type: str = "",
    shape: str = "", confidence: str = "", fault_type: str = "",
    fault_evidence: str = "", detector_plan: dict | None = None,
    scores: dict | None = None, contributions: tuple = (),
    evidence_rows: tuple = (), past_conclusion: str = "",
    profile: Any = None, ledger: Ledger | None = None, basis: str = "",
    flags: tuple[str, ...] = (), quality: Any = None, consensus: Any = None,
    extra_audit: dict | None = None,
) -> KernelAssessment:
    current = ordered[-1]
    audit: dict[str, Any] = {"stage": outcome, "basis": basis}
    if profile is not None:
        audit["profile"] = profile.to_dict()
    if extra_audit:
        audit.update(extra_audit)
    assessment = KernelAssessment(
        meter_id=current.meter_id,
        period=current.period,
        building_code=current.building_code,
        dept_code=current.dept_code,
        energy_type=current.energy_type,
        unit=current.unit,
        outcome=outcome,
        dev_ratio=dev_ratio,
        direction=direction,
        anomaly_type=anomaly_type,
        shape=shape,
        confidence=confidence,
        fault_type=fault_type,
        fault_evidence=fault_evidence,
        detector_plan=detector_plan,
        scores=scores or {},
        threshold=threshold,
        contributions=contributions,
        evidence_rows=evidence_rows,
        past_conclusion=past_conclusion,
        source_row=current.source_row,
        quality=quality,
        consensus=consensus,
        basis=basis,
        flags=flags,
        audit=audit,
    )
    _write_verdict_audit(ledger, assessment, profile=profile)
    return assessment


def _write_verdict_audit(ledger: Ledger | None, assessment: KernelAssessment,
                         profile: Any = None) -> None:
    """每条判定（含正常、异常、不可判定）都写一条审计记录：
    profile / plan(detector_name+contamination+source) / scores / threshold /
    contributing_features / 证据行；审计可按 (meter_id, period) 反查完整判定链。
    """
    if ledger is None:
        return
    plan = assessment.detector_plan or {}
    ledger.add_audit(
        actor="system",
        action="verdict",
        meter_id=assessment.meter_id,
        period=assessment.period,
        detail={
            "outcome": assessment.outcome,
            "profile": (profile.to_dict() if profile is not None
                        else assessment.audit.get("profile")),
            "plan": {
                "detector_name": plan.get("detector_name", ""),
                "contamination": plan.get("contamination"),
                "source": plan.get("source", ""),
            },
            "scores": assessment.scores,
            "threshold": assessment.threshold,
            "contributing_features": [
                {"name": c.name, "z_score": c.z_score, "direction": c.direction}
                for c in assessment.contributions
            ],
            "evidence_rows": [
                {"ts": r.ts.isoformat(), "value": r.value, "baseline": r.baseline,
                 "z": r.z, "source_row": r.source_row}
                for r in assessment.evidence_rows
            ],
            "abstain_reason": assessment.abstain_reason,
            "fault_type": assessment.fault_type,
            "confidence": assessment.confidence,
            "source_row": assessment.source_row,
        },
        reason=assessment.audit.get("detail", "") or assessment.fault_evidence,
    )


# ---------------------------------------------------------------------------
# 金标准对拍（Task 11 step 2/5/6）
# ---------------------------------------------------------------------------

def _find_gold_path(gold_path: str | Path | None = None) -> Path:
    if gold_path is not None:
        return Path(gold_path)
    candidate = _PROJECT_ROOT / "tests" / "gold" / "gold_cases.jsonl"
    if candidate.exists():
        return candidate
    raise FileNotFoundError(f"金标准夹具不存在：{candidate}")


def load_gold_cases(gold_path: str | Path | None = None) -> list[dict[str, Any]]:
    """加载金标准 JSONL（每行一个 case）。"""
    path = _find_gold_path(gold_path)
    cases = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            cases.append(json.loads(line))
    return cases


def _readings_from_case(case: dict[str, Any]) -> tuple[list[MeterReading], dict[str, Any]]:
    """金标准 case → (readings, meta)。

    - ``period_value=null`` 的采样点不进 readings（缺失位由 grid_periods 计）；
    - ``meter_id==''`` 或 ``alt_meter_ids`` 非空 → meta.unbound_reason（短路拒判，
      MeterReading 模型拒空编号，脏行在构造前拦下）；
    - schedules / meter_changes 按 models 构造。
    """
    from datetime import datetime as _dt

    inp = case["input"]
    meta: dict[str, Any] = {
        "unbound_reason": "",
        "platform_period_value": None,
        "grid_periods": None,
        "schedules": [],
        "changes": [],
    }
    meter_id = inp.get("meter_id", "")
    alt = inp.get("alt_meter_ids") or []
    if not meter_id:
        meta["unbound_reason"] = "missing_meter_id"
    elif alt:
        meta["unbound_reason"] = "multi_meter_no"

    energy_type = inp.get("energy_type", "electric")
    unit = {"electric": "kWh", "water": "m3", "steam": "t"}.get(energy_type, "kWh")

    def _mk(entry: dict, idx: int) -> MeterReading | None:
        value = entry.get("period_value")
        if value is None:
            return None  # 缺失采样点
        ts = _dt.fromisoformat(entry["read_ts"])
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=CN_TZ)
        return MeterReading(
            meter_id=meter_id or f"UNBOUND-{idx}",
            building_code=inp.get("building_code", ""),
            dept_code=inp.get("dept_code", ""),
            energy_type=energy_type,
            unit=unit,
            read_ts=ts,
            cum_value=float(entry.get("cum_value", 0.0)),
            period_value=float(value),
            multiplier=float(entry.get("multiplier", 1.0)),
            status=entry.get("status", "normal"),
            source_row=int(entry.get("source_row", idx)),
        )

    readings: list[MeterReading] = []
    for i, entry in enumerate(inp.get("history", [])):
        r = _mk(entry, i)
        if r is not None:
            readings.append(r)
    cur_entry = inp.get("current")
    if cur_entry is not None:
        r = _mk(cur_entry, len(inp.get("history", [])))
        if r is not None:
            readings.append(r)

    meta["grid_periods"] = len(inp.get("history", [])) + (1 if cur_entry else 0)
    for s in inp.get("schedule", []) or []:
        meta["schedules"].append(
            BuildingSchedule(
                building_code=inp.get("building_code", ""),
                day_type=s.get("day_type", "workday"),
                window_start=s.get("window_start", "00:00"),
                window_end=s.get("window_end", "00:00"),
                label=s.get("label", ""),
            )
        )
    for c in inp.get("meter_changes", []) or []:
        change_ts = _dt.fromisoformat(c["change_date"])
        if change_ts.tzinfo is None:
            change_ts = change_ts.replace(tzinfo=CN_TZ)
        meta["changes"].append(
            MeterChange(
                meter_id=meter_id or "UNBOUND",
                old_meter_no=c.get("old_meter_no", ""),
                new_meter_no=c.get("new_meter_no", ""),
                change_date=change_ts,
                multiplier_before=float(c.get("multiplier_before", 1.0)),
                multiplier_after=float(c.get("multiplier_after", 1.0)),
                reason=c.get("reason", ""),
            )
        )
    platform = inp.get("platform_reading")
    if platform and platform.get("period_value") is not None:
        meta["platform_period_value"] = float(platform["period_value"])
    return readings, meta


@dataclass(frozen=True)
class GoldMatrixResult:
    """金标准对拍结果（precision / recall / 拒判率 + 误报漏报行号）。"""

    total: int
    precision: float
    recall: float
    abstain_rate: float
    abstain_coverage: float
    tp: int
    fp: int
    fn: int
    outcome_counts: dict[str, int]
    false_positives: list[dict[str, Any]]
    false_negatives: list[dict[str, Any]]
    mismatches: list[dict[str, Any]]
    anomaly_type_mismatches: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "abstain_rate": round(self.abstain_rate, 4),
            "abstain_coverage": round(self.abstain_coverage, 4),
            "tp": self.tp, "fp": self.fp, "fn": self.fn,
            "outcome_counts": self.outcome_counts,
            "false_positives": self.false_positives,
            "false_negatives": self.false_negatives,
            "mismatches": self.mismatches,
            "anomaly_type_mismatches": self.anomaly_type_mismatches,
        }


def run_gold_matrix(
    gold_path: str | Path | None = None,
    *,
    ledger: Ledger | None = None,
    threshold: float = 0.30,
    min_periods: int = 6,
    missing_rate_max: float = 0.30,
    write_reports: bool = True,
    reports_dir: str | Path | None = None,
) -> GoldMatrixResult:
    """在 tests/gold/ 上对拍判定内核，产出混淆矩阵三指标与误报漏报行号。"""
    cases = load_gold_cases(gold_path)
    rows: list[dict[str, Any]] = []
    for case in cases:
        readings, meta = _readings_from_case(case)
        assessment = assess_case(
            readings,
            schedules=meta["schedules"],
            changes=meta["changes"],
            platform_period_value=meta["platform_period_value"],
            unbound_reason=meta["unbound_reason"],
            bound=not meta["unbound_reason"],
            threshold=threshold,
            min_periods=min_periods,
            missing_rate_max=missing_rate_max,
            ledger=ledger,
            grid_periods=meta["grid_periods"],
        )
        expected = case["expected_verdict"]
        cur_source_row = (case["input"].get("current") or {}).get("source_row", 0)
        rows.append(
            {
                "case_id": case["case_id"],
                "expected": expected,
                "got": assessment.outcome,
                "match": expected == assessment.outcome,
                "source_row": cur_source_row,
                "expected_anomaly_type": case.get("expected_anomaly_type", ""),
                "got_anomaly_type": assessment.anomaly_type,
                "direction": assessment.direction,
                "abstain_reason": assessment.abstain_reason,
                "fault_type": assessment.fault_type,
                "confidence": assessment.confidence,
            }
        )

    tp = sum(1 for r in rows if r["expected"] == OUTCOME_ANOMALY and r["got"] == OUTCOME_ANOMALY)
    fp = sum(1 for r in rows if r["expected"] != OUTCOME_ANOMALY and r["got"] == OUTCOME_ANOMALY)
    fn = sum(1 for r in rows if r["expected"] == OUTCOME_ANOMALY and r["got"] != OUTCOME_ANOMALY)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    abstained_got = sum(1 for r in rows if r["got"] == OUTCOME_ABSTAINED)
    abstain_rate = abstained_got / len(rows) if rows else 0.0
    should_branch = [r for r in rows if r["expected"] in (OUTCOME_ABSTAINED, OUTCOME_KNOWN_FAULT)]
    abstain_coverage = (
        sum(1 for r in should_branch if r["got"] == r["expected"]) / len(should_branch)
        if should_branch else 0.0
    )
    outcome_counts = {o: sum(1 for r in rows if r["got"] == o) for o in OUTCOMES}
    false_positives = [
        {"case_id": r["case_id"], "expected": r["expected"], "got": r["got"],
         "source_row": r["source_row"], "detail": f"方向 {r['direction']}，拒判 {r['abstain_reason']}，坏表 {r['fault_type']}"}
        for r in rows if r["got"] == OUTCOME_ANOMALY and r["expected"] != OUTCOME_ANOMALY
    ]
    false_negatives = [
        {"case_id": r["case_id"], "expected": r["expected"], "got": r["got"],
         "source_row": r["source_row"], "detail": f"内核判 {r['got']}（拒判 {r['abstain_reason']}，坏表 {r['fault_type']}）"}
        for r in rows if r["expected"] == OUTCOME_ANOMALY and r["got"] != OUTCOME_ANOMALY
    ]
    mismatches = [r for r in rows if not r["match"]]
    anomaly_type_mismatches = [
        r for r in rows
        if r["expected"] == OUTCOME_ANOMALY and r["got"] == OUTCOME_ANOMALY
        and r["expected_anomaly_type"] and r["expected_anomaly_type"] != r["got_anomaly_type"]
    ]

    result = GoldMatrixResult(
        total=len(rows), precision=precision, recall=recall,
        abstain_rate=abstain_rate, abstain_coverage=abstain_coverage,
        tp=tp, fp=fp, fn=fn, outcome_counts=outcome_counts,
        false_positives=false_positives, false_negatives=false_negatives,
        mismatches=mismatches, anomaly_type_mismatches=anomaly_type_mismatches,
    )
    if write_reports:
        _write_reports(result, rows, reports_dir)
    return result


def _write_reports(result: GoldMatrixResult, rows: list[dict],
                   reports_dir: str | Path | None) -> None:
    out_dir = Path(reports_dir) if reports_dir else _PROJECT_ROOT / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)

    payload = result.to_dict()
    payload["generated_at"] = datetime.now(CN_TZ).isoformat(timespec="seconds")
    payload["thresholds"] = {"precision_min": 0.90, "recall_min": 0.60, "abstain_rate_min": 0.05}
    (out_dir / "gold-matrix.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    lines = [
        "# 金标准对拍矩阵（reports/gold-matrix.md）",
        "",
        f"> 生成时间：{payload['generated_at']}｜金标准：tests/gold/gold_cases.jsonl（{result.total} 例人工标注）",
        "",
        "## 三指标（门槛写死在 spec.md）",
        "",
        "| 指标 | 实测 | 门槛 | 达标 |",
        "|---|---|---|---|",
        f"| precision | {result.precision:.4f} | ≥ 0.90 | {'达标' if result.precision >= 0.90 else '未达标'} |",
        f"| recall | {result.recall:.4f} | ≥ 0.60 | {'达标' if result.recall >= 0.60 else '未达标'} |",
        f"| 拒判率 | {result.abstain_rate:.4f} | ≥ 0.05 | {'达标' if result.abstain_rate >= 0.05 else '未达标'} |",
        f"| 应分流样本正确分流率 | {result.abstain_coverage:.4f} | —（参考） | — |",
        "",
        "## 判定分布",
        "",
        "| 内核判定 | 条数 |",
        "|---|---|",
    ]
    for outcome in OUTCOMES:
        lines.append(f"| {outcome} | {result.outcome_counts.get(outcome, 0)} |")
    lines += [
        "",
        f"混淆矩阵（异常类）：TP={result.tp} FP={result.fp} FN={result.fn}",
        "",
        "## 误报（FP：内核判异常、金标准非异常）",
        "",
    ]
    if result.false_positives:
        lines.append("| case_id | 金标准 | 内核 | 源行号 | 说明 |")
        lines.append("|---|---|---|---|---|")
        for r in result.false_positives:
            lines.append(f"| {r['case_id']} | {r['expected']} | {r['got']} | {r['source_row']} | {r['detail']} |")
    else:
        lines.append("无。")
    lines += ["", "## 漏报（FN：金标准异常、内核未判异常）", ""]
    if result.false_negatives:
        lines.append("| case_id | 金标准 | 内核 | 源行号 | 说明 |")
        lines.append("|---|---|---|---|---|")
        for r in result.false_negatives:
            lines.append(f"| {r['case_id']} | {r['expected']} | {r['got']} | {r['source_row']} | {r['detail']} |")
    else:
        lines.append("无。")
    lines += ["", "## 全部不一致用例（含坏表/拒判分流细节）", ""]
    if result.mismatches:
        lines.append("| case_id | 期望 | 内核 | 源行号 | 拒判原因 | 坏表类型 |")
        lines.append("|---|---|---|---|---|---|")
        for r in result.mismatches:
            lines.append(
                f"| {r['case_id']} | {r['expected']} | {r['got']} | {r['source_row']} "
                f"| {r['abstain_reason'] or '—'} | {r['fault_type'] or '—'} |"
            )
    else:
        lines.append("无——63 例全部与金标准一致。")
    lines += [
        "",
        "## 异常形态精化不一致（outcome 一致、anomaly_type 不同，仅记录不判失败）",
        "",
    ]
    if result.anomaly_type_mismatches:
        lines.append("| case_id | 期望形态 | 内核形态 | 源行号 |")
        lines.append("|---|---|---|---|")
        for r in result.anomaly_type_mismatches:
            lines.append(
                f"| {r['case_id']} | {r['expected_anomaly_type']} | {r['got_anomaly_type']} | {r['source_row']} |"
            )
    else:
        lines.append("无。")
    lines += [
        "",
        "> 每条误报/漏报均可逐条点回 gold case_id 与抄表源行号（source_row）。",
        "> 门槛未达标时须在本报告与 task proof 中如实记录实测值与差距原因，不得靠调参掩盖。",
        "",
    ]
    (out_dir / "gold-matrix.md").write_text("\n".join(lines), encoding="utf-8")


__all__ = [
    "OUTCOME_ANOMALY",
    "OUTCOME_ABSTAINED",
    "OUTCOME_KNOWN_FAULT",
    "OUTCOME_NORMAL",
    "OUTCOMES",
    "GoldMatrixResult",
    "KernelAssessment",
    "assess_case",
    "load_gold_cases",
    "run_gold_matrix",
]