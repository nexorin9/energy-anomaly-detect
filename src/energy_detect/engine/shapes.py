"""异常形态分类器（Task 29）。

同一个偏离在不同形态下该用不同检测器：阶跃该用 MatrixProfile，恒值该用
KShape，漂移该用 SpectralResidual。本条把形态识别独立成一层，并把形态
反馈给 id 8 的选型（形态 → 检测器偏好），避免所有表计一律跑同一组检测器。

判别输入是**窗口内偏离序列的形态特征**（相对基线均值与波动幅度）：

- ``constant`` 恒值：窗口内数值几乎完全重复（极差 < 0.1% × |均值|）；
- ``spike`` 单点尖峰：恰 1 个点偏离 > 3×spread，其余贴近基线；
- ``step`` 阶跃：存在分割点使前后段均值差 > 2×spread 且尾段保持（非回归）；
- ``drift`` 漂移：线性趋势显著（总变化 > 1.5×spread）且无单点突变；
- ``outlier_cluster`` 离群团：≥2 个邻近点偏离 > 2.5×spread 且序列回归基线；
- ``none``：以上都不满足。

**形态判定优先于异常判定**（``route_after_shape``）：形态为恒值时交由
id 27 的坏表判据接手；形态为阶跃时优先检查 id 20 的换表记录（R1）。
阈值均为经验推断（spec.md 口径纪律），待动力科按本院计量口径确认。
"""

from __future__ import annotations

from dataclasses import dataclass

#: 五类形态 + 无形态
SHAPES = ("step", "drift", "constant", "spike", "outlier_cluster", "none")

#: 形态 → 检测器偏好映射（id 8 选型消费；检测器名与 kb_data.json 一致）
SHAPE_DETECTOR_PREFERENCE: dict[str, tuple[str, ...]] = {
    "step": ("matrix_profile", "kshape"),
    "constant": ("kshape", "iforest"),
    "drift": ("spectral_residual", "iforest"),
    "spike": ("ecod", "iforest"),
    "outlier_cluster": ("iforest", "ecod"),
    "none": (),
}

# 经验阈值（待动力科确认）
_CONSTANT_REL_TOL = 0.001  # 恒值：极差 < 0.1% × |均值|
_SPIKE_DEV = 3.0  # 尖峰：单点偏离 > 3×spread
_SPIKE_REST_TOL = 1.0  # 尖峰：其余点偏离 < 1×spread
_STEP_DEV = 2.0  # 阶跃：前后段均值差 > 2×spread
_DRIFT_DEV = 1.5  # 漂移：总变化 > 1.5×spread
_CLUSTER_DEV = 2.5  # 离群团：点偏离 > 2.5×spread
_CLUSTER_RETURN_TOL = 1.0  # 离群团：尾点回归 < 1×spread


@dataclass(frozen=True)
class ShapeResult:
    """一条窗口序列的形态判定结果。"""

    shape: str
    confidence: float  # 0–1
    detector_preference: tuple[str, ...]
    detail: str = ""

    def __post_init__(self) -> None:
        if self.shape not in SHAPES:
            raise ValueError(f"未知形态：{self.shape}")


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs) if xs else 0.0


def classify_shape(values: list[float], baseline_mean: float, baseline_spread: float) -> ShapeResult:
    """对窗口内数值序列做形态判别。

    ``baseline_mean`` / ``baseline_spread`` 为该表计该桶基线的期望值与
    波动幅度（id 21 产出）；spread ≤ 0 时以 |baseline_mean| 的 1% 兜底，
    避免除零。窗口长度 < 3 时不判形态（返回 none）。
    """
    n = len(values)
    if n < 3:
        return ShapeResult("none", 0.0, (), "窗口长度不足，不判形态")

    spread = baseline_spread if baseline_spread > 0 else max(abs(baseline_mean) * 0.01, 1e-9)
    devs = [v - baseline_mean for v in values]
    pref = SHAPE_DETECTOR_PREFERENCE

    # 1) 恒值：极差近 0
    rng = max(values) - min(values)
    if rng < _CONSTANT_REL_TOL * max(abs(_mean(values)), 1e-9):
        return ShapeResult(
            "constant",
            _clamp01(0.9),
            pref["constant"],
            f"窗口极差 {rng:.6g} < 0.1%×均值，数值几乎完全重复",
        )

    # 2) 单点尖峰：恰 1 点大幅偏离，其余贴近基线
    big = [i for i, d in enumerate(devs) if abs(d) > _SPIKE_DEV * spread]
    rest_close = all(abs(d) <= _SPIKE_REST_TOL * spread for i, d in enumerate(devs) if i not in big)
    if len(big) == 1 and rest_close:
        conf = _clamp01(0.6 + (abs(devs[big[0]]) / spread - _SPIKE_DEV) / _SPIKE_DEV * 0.35)
        return ShapeResult(
            "spike",
            conf,
            pref["spike"],
            f"第 {big[0]} 点偏离 {devs[big[0]] / spread:.1f}×spread > {_SPIKE_DEV}×，其余贴近基线",
        )

    # 3) 阶跃：存在分割点使前后段均值差显著、分割处相邻突变、且尾段保持
    #    （相邻突变条件把「渐变漂移的尾段」与「单点跳变的阶跃」分开）
    best_step: tuple[float, int] | None = None
    for k in range(2, n - 1):
        prefix, suffix = values[:k], values[k:]
        gap = abs(_mean(suffix) - _mean(prefix))
        tail_keeps = abs(values[-1] - _mean(prefix)) > _STEP_DEV * spread
        suffix_stable = (max(suffix) - min(suffix)) < _STEP_DEV * spread
        jump_at_split = abs(values[k] - values[k - 1]) > _DRIFT_DEV * spread
        if gap > _STEP_DEV * spread and tail_keeps and suffix_stable and jump_at_split:
            if best_step is None or gap > best_step[0]:
                best_step = (gap, k)
    if best_step is not None:
        gap, k = best_step
        conf = _clamp01(0.6 + (gap / spread - _STEP_DEV) / _STEP_DEV * 0.35)
        return ShapeResult(
            "step",
            conf,
            pref["step"],
            f"分割点 {k}：前后段均值差 {gap / spread:.1f}×spread > {_STEP_DEV}× 且尾段保持",
        )

    # 4) 漂移：总变化显著且无单点突变
    total_change = values[-1] - values[0]
    max_adjacent = max(abs(b - a) for a, b in zip(values, values[1:]))
    if abs(total_change) > _DRIFT_DEV * spread and max_adjacent < _DRIFT_DEV * spread:
        conf = _clamp01(0.6 + (abs(total_change) / spread - _DRIFT_DEV) / _DRIFT_DEV * 0.35)
        direction = "上升" if total_change > 0 else "下降"
        return ShapeResult(
            "drift",
            conf,
            pref["drift"],
            f"窗口总变化 {direction} {abs(total_change) / spread:.1f}×spread，无单点突变",
        )

    # 5) 离群团：≥2 个邻近点大幅偏离且序列回归基线
    cluster_idx = [i for i, d in enumerate(devs) if abs(d) > _CLUSTER_DEV * spread]
    if len(cluster_idx) >= 2:
        consecutive = any(b - a <= 2 for a, b in zip(cluster_idx, cluster_idx[1:]))
        returns = abs(devs[-1]) < _CLUSTER_RETURN_TOL * spread
        if consecutive and returns:
            conf = _clamp01(0.6 + (len(cluster_idx) - 2) * 0.1 + 0.2)
            return ShapeResult(
                "outlier_cluster",
                conf,
                pref["outlier_cluster"],
                f"{len(cluster_idx)} 个邻近点偏离 > {_CLUSTER_DEV}×spread 且尾点回归基线",
            )

    return ShapeResult("none", _clamp01(0.3), pref["none"], "未命中任何形态特征")


def route_after_shape(shape_result: ShapeResult, has_change_record: bool) -> str:
    """形态判定优先于异常判定的分流。

    - ``constant`` → ``'fault_check'``：交由 id 27 坏表判据接手（R3）；
    - ``step`` 且有换表记录 → ``'change_check'``：优先检查 id 20 换表台账
      （R1：换表阶跃不判用能异常）；
    - 其余 → ``'detect'``：正常走检测器判定。
    """
    if shape_result.shape == "constant":
        return "fault_check"
    if shape_result.shape == "step" and has_change_record:
        return "change_check"
    return "detect"


__all__ = [
    "SHAPES",
    "SHAPE_DETECTOR_PREFERENCE",
    "ShapeResult",
    "classify_shape",
    "route_after_shape",
]