"""逐条解释：贡献特征 + 方向 + 证据行（Task 26）。

源产品证据（``github_ref/pyod/``，只读不 import）：

- ``pyod/utils/ad_engine.py:809 explain_findings``：逐样本输出
  ``index / score / percentile / label / narrative``；
  ``percentile = mean(scores <= score) * 100``（:862），
  ``label = 'anomaly' if score > threshold else 'normal'``（:863）。
- ``pyod/utils/_quality_metrics.py:280 feature_contributions``：top-5
  **|z| 降序**；entry 含 ``feature / name / value / mean / z_score /
  direction``；``z_score`` 存**绝对值**，方向由 signed_z 符号给出
  （``'high' if signed_z >= 0 else 'low'``，:351-352）；std=0 的列按
  ``std_safe=1.0`` 处理（:333，本模块对应「样本不足 → z 留空」的院内
  更严裁剪：方差 0 直接标 ``basis='absolute'`` 而不是硬除 1）。

院内改写（差异均已在代码内注明）：

1. 特征名换成**中文窗口标签**（``窗口第 N 点 YYYY-MM-DD``）——spec.md
   「开源对照」表「逐条解释与方向」行：保留 z 分 + direction 语义，
   特征名换中文窗口标签。
2. z 分用**窗口内自身历史**（``history_values``，该表计自己的历史读数）
   计算，**不跨表计混算**：``meter_id`` 只是批次标签，z 只依赖传入的
   ``history_values``。
3. 证据行接**抄表源行号**：每条 :class:`~energy_detect.models.EvidenceRow`
   的 ``source_row`` 与 ``ts`` 取自与窗口 ``start_idx`` 对齐的读数行，
   界面上可点回原始抄表行核对——本产品区别于「只给一个告警分数」的关键。
4. 样本不足（``history_values`` < 2 或方差 0）→ z 留空（``None``）并标
   ``basis='absolute'``（只给绝对偏离，按 ``|value - baseline_mean|``
   降序给 top-k）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Sequence

from ..models import EvidenceRow

if TYPE_CHECKING:  # pragma: no cover
    from ..models import MeterReading
    from .detectors import DetectorRunResult
    from .windows import Window

#: 窗口内采样点对齐读数的数值容差（错行即报错，不静默点错行）
_VALUE_ALIGNMENT_TOL = 1e-9

#: 历史方差低于该值视为「方差 0」→ z 留空标 absolute
_ZERO_SPREAD_EPS = 1e-12


@dataclass(frozen=True)
class Contribution:
    """一个贡献特征（窗口内一个采样点），照源 feature_contributions 语义。

    - ``feature``：窗口内采样点序号（0 起）；
    - ``name``：中文窗口标签（如 ``窗口第 3 点 2026-09-15``，序号 1 起）；
    - ``value`` / ``mean``：该点实测值 / 参照均值（window_z 口径 =
      自身历史均值；absolute 口径 = 基线均值 ``baseline_mean``）；
    - ``z_score``：窗口内自身历史 z 分的**绝对值**（照源 :350 存 abs）；
      样本不足（history < 2 或方差 0）时为 ``None``；
    - ``direction``：``'high'`` / ``'low'``，由 **signed_z** 符号给出
      （``>= 0 → 'high'``，照源 :351-352）；absolute 口径由
      ``value - baseline_mean`` 符号给出。
    """

    feature: int
    name: str
    value: float
    mean: float
    z_score: float | None
    direction: str


@dataclass(frozen=True)
class Explanation:
    """一条逐窗解释（照源 explain_findings 的 entry + 院内证据行扩展）。

    - ``percentile``：``mean(scores <= score) * 100``（照源 :862）；
      调用方未提供完整分数向量（``all_scores=None``）时退化为
      ``100.0``（单样本口径，文档化差异）；
    - ``label``：``'anomaly'`` / ``'normal'``（``score > threshold``，
      照源 :863）；
    - ``narrative``：中文叙述，必含分数 / 百分位 / 阈值；
    - ``contributing_features``：top-k（默认 5）**|z| 降序**；
    - ``evidence_rows``：窗口内逐采样点 ts/value/baseline/z/source_row；
    - ``basis``：``'window_z'``（窗口内自身历史 z 可算）或
      ``'absolute'``（样本不足，只给绝对偏离）。
    """

    meter_id: str
    period: str
    score: float
    percentile: float
    label: str
    narrative: str
    contributing_features: tuple[Contribution, ...]
    evidence_rows: tuple[EvidenceRow, ...]
    basis: str


def _history_z_stats(history_values: Sequence[float]) -> tuple[bool, float, float]:
    """窗口内自身历史的 (可算 z, 均值, 标准差)。

    样本不足（< 2 个）或方差 0（标准差 ≤ 1e-12）→ 不可算 z。
    总体标准差（ddof=0，与源 ``np.std`` 默认一致）。
    """
    hist = [float(h) for h in history_values]
    n = len(hist)
    if n < 2:
        return False, (hist[0] if n == 1 else 0.0), 0.0
    mean = math.fsum(hist) / n
    var = math.fsum((x - mean) ** 2 for x in hist) / n
    std = math.sqrt(var)
    if std <= _ZERO_SPREAD_EPS:
        return False, mean, std
    return True, mean, std


def _point_label(ts: datetime, point_index: int) -> str:
    """中文窗口标签：``窗口第 N 点 YYYY-MM-DD``（N 为 1 起序号）。"""
    return f"窗口第 {point_index + 1} 点 {ts:%Y-%m-%d}"


def explain_window(
    meter_id: str,
    period: str,
    window: "Window",
    baseline_mean: float,
    baseline_spread: float,
    score: float,
    threshold: float,
    history_values: Sequence[float],
    readings: Sequence["MeterReading"],
    top_k: int = 5,
    all_scores: Sequence[float] | None = None,
) -> Explanation:
    """对单个超阈窗口产出逐条解释（照源 explain_findings 单条语义）。

    任务书签名之外补两个参数（均为文档化扩展，原因见下）：

    - ``readings``：该表计的有序读数（证据行的 ``ts`` / ``source_row``
      必须能点回抄表原表行号，Window 只带首行 source_row，逐点行号由
      ``start_idx`` 对齐读数得到——任务书「证据行」一节的简化方案）；
    - ``all_scores``（可选）：同一检测器运行的完整窗口分数向量——
      源 percentile 用 ``scores_train`` 全体（ad_engine.py:862），单窗
      入口自身看不到全量分数；``explain_results`` 主路径恒传入。缺省时
      percentile 退化为 100.0（单样本口径）。

    对齐校验：读数不足 / 窗口越界 / meter_id 不一致 / 数值错位都显式抛
    ``ValueError``——证据行点错行比报错更伤审计信任。
    """
    if not readings:
        raise ValueError("证据行需要 readings（source_row 必须可点回抄表原表行号）")
    ordered = sorted(readings, key=lambda r: r.read_ts)
    end_idx = window.start_idx + window.size
    if end_idx > len(ordered):
        raise ValueError(
            f"窗口越界：start_idx={window.start_idx} + size={window.size} "
            f"超过读数条数 {len(ordered)}"
        )

    # z 参照：窗口内自身历史（不跨表计混算；meter_id 只是批次标签）
    z_ok, hist_mean, hist_std = _history_z_stats(history_values)
    basis = "window_z" if z_ok else "absolute"

    window_rows = list(ordered[window.start_idx : end_idx])
    contributions: list[Contribution] = []
    evidence_rows: list[EvidenceRow] = []
    for j, reading in enumerate(window_rows):
        value = float(window.values[j])
        # 对齐校验：读数与窗口必须逐点一致（否则 source_row 会点错行）
        if reading.meter_id != window.meter_id:
            raise ValueError(
                f"readings 与窗口表计不一致：读数 {reading.meter_id!r} vs "
                f"窗口 {window.meter_id!r}"
            )
        if abs(float(reading.period_value) - value) > _VALUE_ALIGNMENT_TOL:
            raise ValueError(
                f"readings 与窗口第 {j} 点数值错位：{reading.period_value} vs {value}"
            )
        if z_ok:
            signed_z = (value - hist_mean) / hist_std
            z_score: float | None = abs(signed_z)
            mean_ref = hist_mean
            direction = "high" if signed_z >= 0 else "low"
            evidence_z: float | None = signed_z
        else:
            deviation = value - float(baseline_mean)
            z_score = None
            mean_ref = float(baseline_mean)
            direction = "high" if deviation >= 0 else "low"
            evidence_z = None
        contributions.append(
            Contribution(
                feature=j,
                name=_point_label(reading.read_ts, j),
                value=value,
                mean=mean_ref,
                z_score=z_score,
                direction=direction,
            )
        )
        evidence_rows.append(
            EvidenceRow(
                ts=reading.read_ts,
                value=value,
                baseline=float(baseline_mean),
                z=evidence_z,
                source_row=int(reading.source_row),
            )
        )

    # top-k：window_z 口径按 |z| 降序；absolute 口径按 |value - baseline|
    # 降序（只给绝对偏离）。同分按窗口内序号升序，保证确定性。
    def _rank_key(c: Contribution) -> tuple[float, int]:
        magnitude = (
            abs(c.z_score)
            if c.z_score is not None
            else abs(c.value - float(baseline_mean))
        )
        return (-magnitude, c.feature)

    ranked = sorted(contributions, key=_rank_key)[: max(0, int(top_k))]

    # percentile（照源 :862）；label（照源 :863）
    if all_scores is not None and len(all_scores) > 0:
        pop = [float(s) for s in all_scores]
        percentile = sum(1 for s in pop if s <= score) / len(pop) * 100.0
    else:
        percentile = 100.0  # 未提供完整分数向量 → 单样本口径（文档化）
    label = "anomaly" if score > threshold else "normal"

    narrative = (
        f"表计 {meter_id} 期间 {period} 窗口 {window.window_start:%Y-%m-%d}"
        f"至 {window.window_end:%Y-%m-%d} 样本分 {score:.4f}"
        f"（百分位 {percentile:.1f}%），判为 {label}（阈值 {threshold:.4f}）。"
    )
    if basis == "absolute":
        narrative += (
            f"自身历史样本不足或方差为 0（基线 {float(baseline_mean):.4f} ± "
            f"{float(baseline_spread):.4f}），z 分留空，只给绝对偏离。"
        )
    if ranked:
        top = ranked[0]
        top_mag = (
            f"z={top.z_score:.4f}"
            if top.z_score is not None
            else f"偏离={top.value - float(baseline_mean):+.4f}"
        )
        narrative += (
            f"主要偏离：{top.name}（{top_mag}，偏{'高' if top.direction == 'high' else '低'}）。"
        )

    return Explanation(
        meter_id=meter_id,
        period=period,
        score=float(score),
        percentile=float(percentile),
        label=label,
        narrative=narrative,
        contributing_features=tuple(ranked),
        evidence_rows=tuple(evidence_rows),
        basis=basis,
    )


def explain_results(
    results: Sequence["DetectorRunResult"],
    windows: Sequence["Window"],
    baseline_mean: float,
    baseline_spread: float,
    meter_id: str,
    period: str,
    history_values: Sequence[float],
    readings: Sequence["MeterReading"],
    failed_log: list[str] | None = None,
) -> list[Explanation]:
    """对一批检测结果逐条解释：每个**未失败**结果的每个**超阈**窗口一条。

    失败结果（``failed=True``）跳过；``failed_log`` 传入列表时把
    ``检测器名: 错误`` 追加进去留痕（任务书「可选记录」）。分数数与窗口数
    不一致显式抛 ``ValueError``——错位解释比不解释更伤审计信任。
    """
    explanations: list[Explanation] = []
    for res in results:
        if res.failed:
            if failed_log is not None:
                failed_log.append(f"{res.detector_name}: {res.error}")
            continue
        if len(res.window_scores) != len(windows):
            raise ValueError(
                f"检测器 {res.detector_name!r} 分数数 {len(res.window_scores)} "
                f"与窗口数 {len(windows)} 不一致，无法逐窗对齐解释"
            )
        for i, window in enumerate(windows):
            score = float(res.window_scores[i])
            if score > res.threshold:  # 超阈窗口（与 label 同一方向）
                explanations.append(
                    explain_window(
                        meter_id=meter_id,
                        period=period,
                        window=window,
                        baseline_mean=baseline_mean,
                        baseline_spread=baseline_spread,
                        score=score,
                        threshold=res.threshold,
                        history_values=history_values,
                        readings=readings,
                        all_scores=res.window_scores,
                    )
                )
    return explanations


__all__ = [
    "Contribution",
    "Explanation",
    "explain_results",
    "explain_window",
]