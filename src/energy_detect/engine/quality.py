"""三指标质量门控（id 31）：separation / agreement / stability。

源语义真源（只读参照，产品代码不 import）：
``github_ref/pyod/pyod/utils/_quality_metrics.py:38 compute_quality``。
照源三指标逐条实现，verdict 阈值按本轮任务书调整（经验推断）：

* ``separation``：命中组与其余组的相对均分差
  ``clip(anomaly_mean / (inlier_mean + 1e-10) - 1, 0, 1)``（照源 :107-110）；
  无命中 / 全命中 / 分数非有限 → 0.0（照源 :103-105，不除零）；
* ``agreement``：跨检测器成对 Spearman 秩相关均值
  （``scipy.stats.spearmanr``；负相关截 0、非有限取 0，照源 :482-486；
  **<2 个检测器 → 1.0**，本轮任务书口径——源用 0.5 兜底，此处按任务书
  改为 1.0，偏差已在交付说明记录）；
* ``stability``：秩 k 截断处标准化分差
  ``(score[rank_k] - score[rank_k+1]) / scores.std()`` 截断 [0,1]，
  ``k = labels.sum()``（照源 :122-129；std==0 → 0.0，即分数全并列）；
* ``overall`` = 三者均值；``verdict``：≥0.66 high / ≥0.33 medium / 否则 low
  （**阈值经验推断**，源为 0.7/0.4，本轮按任务书下调，注释待动力科确认）；
* ``low_confidence``：verdict=low → True——该条判定标低可信进人工复核
  （内核写 ``confidence='low_confidence'``），而不是直接判异常。

纯函数模块：无 I/O、不写台账。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

import numpy as np
from scipy.stats import spearmanr

#: verdict 档位阈值（经验推断：任务书给定 0.66 / 0.33，源为 0.7 / 0.4）
VERDICT_HIGH_THRESHOLD: float = 0.66
VERDICT_MEDIUM_THRESHOLD: float = 0.33


@dataclass(frozen=True)
class QualityResult:
    """一条判定结果的质量门控产出。"""

    separation: float
    agreement: float
    stability: float
    overall: float
    verdict: str  # 'high' | 'medium' | 'low'
    explanation: str
    low_confidence: bool  # verdict=low → True：标低可信进人工复核

    def __post_init__(self) -> None:
        if self.verdict not in ("high", "medium", "low"):
            raise ValueError(f"verdict 必须是 high/medium/low，实为 {self.verdict!r}")
        if self.low_confidence != (self.verdict == "low"):
            raise ValueError("low_confidence 必须与 verdict=='low' 一致")


def verdict_from_overall(overall: float) -> str:
    """overall → verdict 三档映射（边界含等号：≥0.66 high，≥0.33 medium）。"""
    if overall >= VERDICT_HIGH_THRESHOLD:
        return "high"
    if overall >= VERDICT_MEDIUM_THRESHOLD:
        return "medium"
    return "low"


def _pairwise_agreement(per_detector_scores: Sequence[Sequence[float]]) -> float:
    """跨检测器成对 Spearman 秩相关均值；<2 个检测器 → 1.0（任务书口径）。"""
    arrays = [np.asarray(s, dtype=np.float64) for s in per_detector_scores]
    if len(arrays) < 2:
        return 1.0
    correlations: list[float] = []
    for i in range(len(arrays)):
        for j in range(i + 1, len(arrays)):
            rho, _ = spearmanr(arrays[i], arrays[j])
            rho = float(rho)
            # 照源：负相关截 0；并列分数导致 rho 非有限 → 取 0
            correlations.append(max(0.0, rho) if math.isfinite(rho) else 0.0)
    return float(np.mean(correlations)) if correlations else 1.0


def compute_quality(
    scores: Sequence[float],
    labels: Sequence[int],
    per_detector_scores: list,
) -> QualityResult:
    """照源 ``_quality_metrics.py:38 compute_quality`` 计算三指标并门控。

    参数：

    * ``scores``：共识（或秩平均）异常分，越高越异常；
    * ``labels``：0/1 二值标签（1 = 命中），``k = labels.sum()`` 为截断位；
    * ``per_detector_scores``：各成功检测器的分数列表（agreement 用）；
      空列表 → agreement=1.0，不报错。

    长度不一致显式报错，不猜测截断。
    """
    score_arr = np.asarray(list(scores), dtype=np.float64)
    label_arr = np.asarray(list(labels), dtype=int)
    if score_arr.shape != label_arr.shape or score_arr.ndim != 1:
        raise ValueError(
            f"scores 与 labels 必须等长一维，实为 {score_arr.shape} vs {label_arr.shape}"
        )
    n_samples = label_arr.shape[0]
    for detector_no, det in enumerate(per_detector_scores or ()):
        det_arr = np.asarray(det, dtype=np.float64)
        if det_arr.shape != score_arr.shape:
            raise ValueError(
                f"检测器 #{detector_no} 分数长度 {det_arr.shape} 与 scores "
                f"{score_arr.shape} 不一致"
            )

    nonfinite = not bool(np.all(np.isfinite(score_arr)))
    n_anomalies = int(label_arr.sum())

    # separation：命中组 vs 其余组的相对均分差（照源 :103-110）
    if nonfinite or n_anomalies == 0 or n_anomalies == n_samples:
        separation = 0.0
    else:
        anomaly_mean = float(np.mean(score_arr[label_arr == 1]))
        inlier_mean = float(np.mean(score_arr[label_arr == 0]))
        separation = float(
            np.clip(anomaly_mean / (inlier_mean + 1e-10) - 1.0, 0.0, 1.0)
        )

    # agreement：跨检测器成对 Spearman 均值（<2 个检测器 → 1.0）
    agreement = _pairwise_agreement(per_detector_scores or [])

    # stability：秩 k 截断处标准化分差（照源 :118-129）
    if nonfinite or n_anomalies == 0 or n_anomalies >= n_samples:
        stability = 0.0
    else:
        sorted_scores = np.sort(score_arr)[::-1]
        gap = float(sorted_scores[n_anomalies - 1] - sorted_scores[n_anomalies])
        std = float(score_arr.std())  # 总体标准差（ddof=0，照源）
        stability = 0.0 if std == 0.0 else float(np.clip(gap / std, 0.0, 1.0))

    overall = float(np.mean([separation, agreement, stability]))
    verdict = verdict_from_overall(overall)
    explanation = (
        f"separation={separation:.2f}, agreement={agreement:.2f}, "
        f"stability={stability:.2f} (cutoff gap) → {verdict}"
        + ("（低可信：进人工复核，不直接判异常）" if verdict == "low" else "")
    )
    return QualityResult(
        separation=separation,
        agreement=agreement,
        stability=stability,
        overall=overall,
        verdict=verdict,
        explanation=explanation,
        low_confidence=(verdict == "low"),
    )


def quality_gate(results: Sequence[QualityResult]) -> list[bool]:
    """逐条返回是否低可信；低可信条目由内核标 ``confidence='low_confidence'``
    并进人工复核队列，而不是直接判异常。"""
    return [bool(r.low_confidence) for r in results]


__all__ = [
    "VERDICT_HIGH_THRESHOLD",
    "VERDICT_MEDIUM_THRESHOLD",
    "QualityResult",
    "compute_quality",
    "quality_gate",
    "verdict_from_overall",
]