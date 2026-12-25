"""检测器构建与执行（Task 10）。

源产品证据（``github_ref/pyod/``，只读不 import）：

- ``pyod/utils/ad_engine.py:625 build_detector`` / ``:677 run_detection``：
  计划 → 未拟合检测器 → ``fit`` → ``decision_scores_`` / ``labels_`` /
  ``threshold_``；逐检测器失败不中断整批。
- ``pyod/utils/_detector_factory.py:22-42 _accepts_random_state``：只认
  ``__init__`` **显式声明**的 ``random_state`` 参数（``**kwargs`` 吸收不算），
  不接受就不塞种子；``plan['params']`` 已带 ``random_state`` 时以 plan 为准
  （:87-90，显式调用方意图覆盖引擎默认）。
- ``pyod/models/base.py`` 前 120 行：BaseDetector 的 API 形状——
  ``fit(X)`` → ``decision_scores_``（越高越异常）/ ``labels_``（0/1）/
  ``threshold_``（contamination 分位）。本模块只看接口形状，不继承其实现。

院内环境约束：pyod 包不可安装（PyPI 不可达，plan.md 预案生效），本模块
**自建**五个检测器实现，行为契约（fit/decision_scores_/labels_/threshold_、
种子纪律、逐检测器 try/except）照旧。KB 条目名与实现类的映射在本模块内
维护（:data:`DETECTOR_REGISTRY`），``run_plan`` 按 ``plan['detector_name']``
查注册表；KB 侧的 status 门控（``time_series_od`` 为
``unavailable_no_torch``）由 id 8 选型层执行，本模块在构建层再拦一道
（:func:`build_detector` 对 ``time_series_od`` 显式抛
:class:`DetectorUnavailableError`，消息写明需 torch，不静默）。

与源的已文档化差异：

1. 源 ``run_detection`` 对单个计划整体计时并直接抛出构建/拟合异常；院内
   ``run_plan`` 对主检测器 + ``alternatives`` **逐个** try/except，失败记录
   ``failed=True`` 与 ``error`` 后继续下一个，整批不崩（全部失败也返回
   全 failed 列表，由判定内核决定拒判）。
2. ``ECODDetector`` 的窗口分取「各维尾概率补集（极端度）的 max」。任务书
   字面「窗口分 = 各维尾概率 max」与「分数越高越异常」方向冲突（尾概率在
   极端处最小，且 ``max`` 会选最正常的一维），故取补集后 max，负单侧极端
   的局限在类 docstring 内注明。
3. ``SpectralResidualDetector`` 的分 = 逐 bin 平均残差能量（对数幅度谱减
   滑动均值后的残差），对 ``log(amp + mean(amp))`` 做地板压缩避免数值零
   bin 造成的人为深谷；「比值」归一在能量量纲差异大的窗口间会反向，故
   用未归一残差能量，已在类 docstring 注明。
"""

from __future__ import annotations

import inspect
import time
from dataclasses import dataclass
from typing import Any

import numpy as np

# --------------------------------------------------------------------------
# 种子纪律（照源 _detector_factory.py:22-42）
# --------------------------------------------------------------------------


def accepts_random_state(cls: type) -> bool:
    """``cls.__init__`` 是否**显式声明** ``random_state`` 参数。

    照源 ``_accepts_random_state``（``_detector_factory.py:22-42``）：只认
    签名里显式出现的 ``random_state``（位置参数或仅关键字参数），经
    ``**kwargs`` 吸收的**不算**——保守检查，防止把种子误转发给不接受
    种子的类（源注释：pyod issue #685）。构建时不接受就不塞。
    """
    try:
        sig = inspect.signature(cls.__init__)
    except (TypeError, ValueError):  # pragma: no cover
        return False
    for name, param in sig.parameters.items():
        if name == "random_state" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


# --------------------------------------------------------------------------
# 结果载体与异常
# --------------------------------------------------------------------------


class DetectorUnavailableError(RuntimeError):
    """需 torch 的检测器（``time_series_od`` 等）未启用时的显式报错。

    不静默降级、不返回空结果：构建层直接抛出，消息写明需 torch；
    ``run_plan`` 会把它捕获为该检测器的 ``failed=True`` 记录（逐检测器
    失败不中断整批）。
    """


@dataclass(frozen=True)
class DetectorRunResult:
    """单个检测器在一批窗口上的执行结果（照源 run_detection 结果键裁剪）。

    - ``window_scores``：逐窗口异常分，**越高越异常**（与源
      ``decision_scores_`` 方向一致，base.py:42-46）；
    - ``labels``：0/1 二值标签（contamination 分位阈值，分数 > 阈值判 1）；
    - ``threshold``：``np.quantile(scores, 1 - contamination)``；
    - ``failed`` / ``error``：逐检测器失败不中断整批的留痕（任务 id 10）。
    """

    detector_name: str
    window_scores: tuple[float, ...]
    labels: tuple[int, ...]
    threshold: float
    failed: bool = False
    error: str = ""
    runtime_ms: float = 0.0


# --------------------------------------------------------------------------
# 公共契约件
# --------------------------------------------------------------------------


def _validate_contamination(contamination: Any) -> float:
    """contamination 必须在 (0, 0.5]（照源 base.py:60-66 的校验语义）。"""
    try:
        c = float(contamination)
    except (TypeError, ValueError):
        raise ValueError(f"contamination 必须是数值，实为 {contamination!r}")
    if not (0.0 < c <= 0.5):
        raise ValueError(f"contamination must be in (0, 0.5], got: {c}")
    return c


def _validate_matrix(X: Any) -> np.ndarray:
    """把输入整理成 ``float64`` 二维矩阵（n_windows × window_size）。

    每个滑窗当一条样本（任务 id 10 契约）：空窗口列表 / 非二维 / 长度
    不一致都显式抛 ``ValueError``——由 ``run_plan`` 的逐检测器 try/except
    记为 ``failed=True``，不中断整批。
    """
    arr = np.asarray(X, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(
            f"检测器输入必须是 (n_windows, window_size) 二维矩阵，实为 shape={arr.shape}"
        )
    if arr.shape[0] < 1:
        raise ValueError("检测器输入为空：没有任何窗口（windows 为空列表）")
    if not np.all(np.isfinite(arr)):
        raise ValueError("检测器输入含 NaN/Inf：窗口数值不合法")
    return arr


def _threshold_and_labels(
    scores: np.ndarray, contamination: float
) -> tuple[float, np.ndarray]:
    """contamination 分位阈值与 0/1 标签（分数越高越异常，> 阈值判 1）。

    阈值 = ``np.quantile(scores, 1 - contamination)``；标签规则与
    ``explain_findings``（ad_engine.py:863 ``score > threshold → anomaly``）
    保持同一方向，避免「run 判异常、解释判正常」的口径分裂。
    """
    threshold = float(np.quantile(scores, 1.0 - contamination))
    labels = (scores > threshold).astype(int)
    return threshold, labels


# --------------------------------------------------------------------------
# 五个检测器实现（院内自建；pyod 不可安装，契约照 BaseDetector 接口形状）
# --------------------------------------------------------------------------


class IForestDetector:
    """孤立森林（sklearn IsolationForest 包装），声明 ``random_state``。

    ``decision_scores_ = -score_samples(X)``：sklearn 原始分越高越正常，
    取负后统一为「越高越异常」。阈值/标签按 contamination 分位重算
    （不用 sklearn 内部 offset_），与其余四个检测器同一口径。
    """

    def __init__(self, contamination: float = 0.1, random_state: int | None = None):
        self.contamination = _validate_contamination(contamination)
        self.random_state = random_state

    def fit(self, X: np.ndarray) -> "IForestDetector":
        from sklearn.ensemble import IsolationForest

        arr = _validate_matrix(X)
        model = IsolationForest(
            contamination=self.contamination, random_state=self.random_state
        )
        model.fit(arr)
        self.decision_scores_ = -model.score_samples(arr)
        self.threshold_, self.labels_ = _threshold_and_labels(
            self.decision_scores_, self.contamination
        )
        return self


class ECODDetector:
    """经验分布（ECOD 语义的院内自建实现），**确定性，不声明 random_state**。

    每维在训练窗口上建 ECDF；逐维尾概率按任务书公式
    ``t = max(1 - F(x), F(-x))``（上尾与符号反射下尾取大）；窗口分取
    各维**尾概率补集（极端度）``1 - t`` 的 max**——任务书字面「窗口分 =
    各维尾概率 max」与「分数越高越异常」方向冲突（尾概率在极端处最小，
    且 max 会选最正常的一维），故取补集后 max，已文档化。

    已知局限：``F(-x)`` 是分布关于 0 对称的假设，**负单侧极端**（窗口内
    所有维都深度偏负、无正常值陪衬）会被低估；院内分项用能以向上尖峰
    为主，且窗口分取各维 max 时正极端维兜底，属可接受裁剪。
    """

    def __init__(self, contamination: float = 0.1):
        self.contamination = _validate_contamination(contamination)

    def fit(self, X: np.ndarray) -> "ECODDetector":
        arr = _validate_matrix(X)
        n = arr.shape[0]
        sorted_cols = np.sort(arr, axis=0)  # (n, d)
        extremeness = np.empty_like(arr)
        for j in range(arr.shape[1]):
            col = sorted_cols[:, j]
            x = arr[:, j]
            # ECDF：F(v) = P(训练值 <= v)，searchsorted right / n
            f_x = np.searchsorted(col, x, side="right") / n
            f_neg_x = np.searchsorted(col, -x, side="right") / n
            tail = np.maximum(1.0 - f_x, f_neg_x)  # 任务书尾概率公式
            extremeness[:, j] = 1.0 - tail
        self.decision_scores_ = extremeness.max(axis=1)
        self.threshold_, self.labels_ = _threshold_and_labels(
            self.decision_scores_, self.contamination
        )
        return self


class SpectralResidualDetector:
    """FFT 谱残差（对数幅度谱 − 滑动均值平滑 → 残差能量），确定性。

    逐窗口：``amp = |rfft(x)|``；对数幅度谱加**均值地板**
    ``log(amp + mean(amp))`` 压缩动态范围（避免数值零 bin 的 log 深谷
    主导残差）；滑动均值（核宽 ``k = max(2, W // 4)``，边缘用端值填充）
    平滑后取残差；窗口分 = 逐 bin 平均残差能量 ``mean(residual^2)``。
    「残差能量比作分」的比值归一在窗口能量量纲差异大时会反向（大能量
    正常窗分母更大、分更低），故用未归一残差能量，已文档化。

    尖峰/阶跃/高频振荡窗口的对数幅度谱出现平滑包络跟不上的峰或纹波，
    残差能量高于平滑趋势型正常窗口，方向满足「越高越异常」。
    """

    def __init__(self, contamination: float = 0.1):
        self.contamination = _validate_contamination(contamination)

    def fit(self, X: np.ndarray) -> "SpectralResidualDetector":
        arr = _validate_matrix(X)
        n_windows, width = arr.shape
        k = max(2, width // 4)
        scores = np.empty(n_windows, dtype=np.float64)
        for i in range(n_windows):
            x = arr[i]
            amp = np.abs(np.fft.rfft(x))
            floor = float(amp.mean()) + 1e-12
            log_amp = np.log(amp + floor)
            smoothed = _moving_average(log_amp, k)
            residual = log_amp - smoothed
            scores[i] = float(np.mean(residual**2))
        self.decision_scores_ = scores
        self.threshold_, self.labels_ = _threshold_and_labels(
            self.decision_scores_, self.contamination
        )
        return self


def _moving_average(y: np.ndarray, k: int) -> np.ndarray:
    """核宽 k 的滑动均值，边缘用端值填充（等长输出，确定性）。"""
    if k <= 1 or len(y) == 0:
        return y.copy()
    pad_left = k // 2
    pad_right = k - 1 - pad_left
    padded = np.concatenate(
        [np.full(pad_left, y[0]), y, np.full(pad_right, y[-1])]
    )
    kernel = np.ones(k, dtype=np.float64) / k
    return np.convolve(padded, kernel, mode="valid")


class MatrixProfileDetector:
    """naive matrix profile（z-normalized Euclidean），确定性。

    把每个窗口行当作一条长度 W 的序列，子序列长 ``m = max(2, W // 3)``；
    逐位置计算到**非平凡最近邻**（``|i - j| >= m``，排除自身与重叠 trivial
    匹配）的 z-normalized Euclidean 距离，即该位置的 matrix profile 值；
    窗口分 = profile 的 **max**（窗口内最独特的子序列 = 异常信号所在；
    平滑正常窗各子序列互为近邻、profile 低）。z 归一遇到 std=0 的常值
    子序列按源 ``feature_contributions`` 的先例置 std_safe=1.0。

    复杂度 O(W^2 * m) / 窗口，窗口长 ≤ 24 时可接受（任务书注记）。
    """

    def __init__(self, contamination: float = 0.1):
        self.contamination = _validate_contamination(contamination)

    def fit(self, X: np.ndarray) -> "MatrixProfileDetector":
        arr = _validate_matrix(X)
        n_windows, width = arr.shape
        m = max(2, width // 3)
        scores = np.empty(n_windows, dtype=np.float64)
        for i in range(n_windows):
            scores[i] = _matrix_profile_score(arr[i], m)
        self.decision_scores_ = scores
        self.threshold_, self.labels_ = _threshold_and_labels(
            self.decision_scores_, self.contamination
        )
        return self


def _matrix_profile_score(series: np.ndarray, m: int) -> float:
    """单条序列的 naive matrix profile 窗口分（profile 的 max）。"""
    width = len(series)
    n_pos = width - m + 1
    if n_pos < 1:
        return 0.0
    if n_pos == 1:
        return 0.0  # 无第二个位置，无非平凡最近邻可言
    # 全部子序列（z-normalized）
    subs = np.empty((n_pos, m), dtype=np.float64)
    for p in range(n_pos):
        seg = series[p : p + m]
        std = float(np.std(seg))
        std_safe = std if std > 0 else 1.0  # 照源 feature_contributions 先例
        subs[p] = (seg - float(np.mean(seg))) / std_safe
    # 距离矩阵（z-normalized Euclidean）
    diff = subs[:, None, :] - subs[None, :, :]
    dist = np.sqrt(np.sum(diff**2, axis=2))
    profile = np.empty(n_pos, dtype=np.float64)
    for p in range(n_pos):
        # 非平凡最近邻：|p - q| >= m（排除自身与重叠 trivial 匹配）
        candidates = [q for q in range(n_pos) if q != p and abs(q - p) >= m]
        if not candidates:
            # 序列太短凑不出非平凡对：退而取最近的其他位置（仍排除自身）
            candidates = [q for q in range(n_pos) if q != p]
        profile[p] = min(dist[p, q] for q in candidates)
    return float(profile.max())


class KShapeDetector:
    """DTW k-means（k=2，DTW 距离，seeded 初始化），声明 ``random_state``。

    每个窗口行当一条形状序列；k-means 以 DTW 距离分配、以**簇内 medoid**
    （到簇内其余成员 DTW 距离和最小的真实窗口）更新质心（DTW 均值无定义，
    medoid 是 k-shape 系算法的标准做法）。初始化用 ``np.random.default_rng
    (random_state)`` 无放回抽 2 个不同窗口为初始质心——同种子逐点可复现。

    窗口分 = 该窗口到**最近质心**的 DTW 距离：正常窗聚成主簇、距离小；
    异常窗远离主簇、距离大（k=2 的第二质心最多吸收一部分异常窗，任务书
    有效性门槛以「异常窗分数高于正常窗」为最低标准，合成矩阵里异常窗
    互不相同以降低被第二质心吸收的程度）。窗口长 ≤ 24。
    """

    _MAX_ITER = 50

    def __init__(self, contamination: float = 0.1, random_state: int | None = None):
        self.contamination = _validate_contamination(contamination)
        self.random_state = random_state

    def fit(self, X: np.ndarray) -> "KShapeDetector":
        arr = _validate_matrix(X)
        n = arr.shape[0]
        if n < 2:
            raise ValueError(f"kshape 需要至少 2 个窗口做 k=2 聚类，实为 {n}")
        rng = np.random.default_rng(self.random_state)
        init_idx = rng.choice(n, size=2, replace=False)
        centroids = [arr[int(i)].copy() for i in init_idx]

        labels = np.full(n, -1, dtype=int)  # 首轮必不相等，保证至少迭代一次
        for _ in range(self._MAX_ITER):
            # 分配：到各质心 DTW 距离最小
            new_labels = np.empty(n, dtype=int)
            dist_to_centroid = np.empty((n, 2), dtype=np.float64)
            for i in range(n):
                for c in range(2):
                    dist_to_centroid[i, c] = _dtw(arr[i], centroids[c])
                new_labels[i] = int(np.argmin(dist_to_centroid[i]))
            # 更新：各簇 medoid（空簇 → 重置为当前最远窗口）
            for c in range(2):
                members = np.where(new_labels == c)[0]
                if len(members) == 0:
                    farthest = int(
                        np.argmax(dist_to_centroid[np.arange(n), 1 - c])
                    )
                    centroids[c] = arr[farthest].copy()
                    continue
                best, best_cost = None, np.inf
                for cand in members:
                    cost = sum(
                        _dtw(arr[cand], arr[m]) for m in members if m != cand
                    )
                    if cost < best_cost:
                        best_cost, best = cost, cand
                centroids[c] = arr[best].copy()
            if np.array_equal(new_labels, labels) and _ > 0:
                labels = new_labels
                break
            labels = new_labels

        self.decision_scores_ = dist_to_centroid[np.arange(n), labels]
        self.threshold_, self.labels_ = _threshold_and_labels(
            self.decision_scores_, self.contamination
        )
        return self


def _dtw(a: np.ndarray, b: np.ndarray) -> float:
    """经典 DTW 距离（局部代价 = 平方欧氏差，输出 = 累计代价开方）。

    O(len(a) * len(b)) 无约束实现；窗口长 ≤ 24 时完全可接受。
    """
    n, m = len(a), len(b)
    prev = np.full(m + 1, np.inf, dtype=np.float64)
    prev[0] = 0.0
    for i in range(1, n + 1):
        cur = np.full(m + 1, np.inf, dtype=np.float64)
        ai = a[i - 1]
        for j in range(1, m + 1):
            cost = (ai - b[j - 1]) ** 2
            cur[j] = cost + min(prev[j], cur[j - 1], prev[j - 1])
        prev = cur
    return float(np.sqrt(prev[m]))


# --------------------------------------------------------------------------
# 注册表 + 构建
# --------------------------------------------------------------------------

#: KB 检测器名 → 实现类（run_plan 按 plan['detector_name'] 查此表）。
#: ``time_series_od`` **不在**注册表内：KB status=unavailable_no_torch，
#: 构建层显式抛 DetectorUnavailableError（见 build_detector）。
DETECTOR_REGISTRY: dict[str, type] = {
    "iforest": IForestDetector,
    "ecod": ECODDetector,
    "spectral_residual": SpectralResidualDetector,
    "matrix_profile": MatrixProfileDetector,
    "kshape": KShapeDetector,
}

#: 需 torch 的检测器名（KB status=unavailable_no_torch 的条目）
TORCH_GATED_DETECTORS: frozenset[str] = frozenset({"time_series_od"})


def build_detector(
    name: str,
    contamination: float,
    seed: int | None = None,
    allow_torch: bool = False,
):
    """按 KB 名构建**未拟合**检测器（照源 build_detector :625 的语义）。

    - 注册表外的名字 → ``ValueError("Unknown detector ...")``（照源
      ``_detector_factory.py:70`` 的报错形状）；
    - ``time_series_od`` → :class:`DetectorUnavailableError`，消息写明需
      torch；``allow_torch=True`` 时本轮仍无实现，同样显式报错不静默；
    - 种子纪律（照源 :87-90）：仅当类 ``__init__`` **显式声明**
      ``random_state``（:func:`accepts_random_state`）且 ``seed is not None``
      时才注入；ECOD / SpectralResidual / MatrixProfile 是确定性的，不声明
      也不接收种子参数。
    """
    if name in TORCH_GATED_DETECTORS:
        if not allow_torch:
            raise DetectorUnavailableError(
                f"检测器 {name!r} 需 torch（KB status=unavailable_no_torch），"
                "院内环境默认未启用；如确需请安装 torch 后显式 allow_torch=True"
            )
        raise DetectorUnavailableError(
            f"检测器 {name!r} 需 torch，且本轮即便 allow_torch=True 也无可用"
            "实现（未随院内环境落地），显式报错不静默降级"
        )
    cls = DETECTOR_REGISTRY.get(name)
    if cls is None:
        raise ValueError("Unknown detector '%s'" % name)
    params: dict[str, Any] = {"contamination": _validate_contamination(contamination)}
    if seed is not None and accepts_random_state(cls):
        params["random_state"] = seed
    return cls(**params)


# --------------------------------------------------------------------------
# 计划执行
# --------------------------------------------------------------------------


def _windows_to_matrix(windows: list) -> np.ndarray:
    """把 :class:`~energy_detect.engine.windows.Window` 列表整成样本矩阵。

    每个滑窗当一条样本（行 = 窗口，列 = 窗口内采样点）。窗口长度不一致
    显式报错（由调用方 try/except 记 failed）。
    """
    if not windows:
        raise ValueError("检测器输入为空：没有任何窗口（windows 为空列表）")
    sizes = {len(w.values) for w in windows}
    if len(sizes) != 1:
        raise ValueError(f"窗口长度必须一致，实为 {sorted(sizes)}")
    return np.array([list(w.values) for w in windows], dtype=np.float64)


def _run_one(
    name: str,
    contamination: float,
    seed: int | None,
    allow_torch: bool,
    windows: list,
) -> DetectorRunResult:
    """跑单个检测器；任何异常都转成 ``failed=True`` 结果（不向上抛）。"""
    started = time.perf_counter()
    try:
        detector = build_detector(
            name, contamination, seed=seed, allow_torch=allow_torch
        )
        matrix = _windows_to_matrix(windows)
        detector.fit(matrix)
        runtime_ms = (time.perf_counter() - started) * 1000.0
        return DetectorRunResult(
            detector_name=name,
            window_scores=tuple(float(s) for s in detector.decision_scores_),
            labels=tuple(int(x) for x in detector.labels_),
            threshold=float(detector.threshold_),
            failed=False,
            error="",
            runtime_ms=runtime_ms,
        )
    except Exception as exc:  # 逐检测器失败不中断整批（任务 id 10 / 源 :677）
        runtime_ms = (time.perf_counter() - started) * 1000.0
        return DetectorRunResult(
            detector_name=name,
            window_scores=(),
            labels=(),
            threshold=0.0,
            failed=True,
            error=f"{type(exc).__name__}: {exc}",
            runtime_ms=runtime_ms,
        )


def run_plan(
    plan: dict,
    windows: list,
    seed: int = 42,
    allow_torch: bool = False,
) -> list[DetectorRunResult]:
    """执行检测计划：主检测器 + ``alternatives`` 逐个跑（照源 run_detection
    :677 的结果键语义，扩成院内逐检测器容错列表）。

    ``plan`` 为 ``DetectionPlan.to_dict()`` 形状
    （``detector_name`` / ``contamination`` / ``source`` / ``alternatives``；
    ``alternatives`` 条目形状 ``{detector_name, contamination, ...}``）。

    种子纪律（照源 :87-90）：``plan['params']['random_state']`` 已带种子时
    **以 plan 为准**，否则用入参 ``seed``；仍只注入给显式声明
    ``random_state`` 的类。

    单个检测器失败（构建或拟合抛错）记录 ``failed=True`` + ``error`` 并继续
    下一个；**全部失败也返回全 failed 列表，不抛**，由判定内核决定拒判。
    """
    if not isinstance(plan, dict):
        raise ValueError(f"plan 必须是 dict，实为 {type(plan).__name__}")
    name = str(plan.get("detector_name", ""))
    contamination = float(plan.get("contamination", 0.1))
    # plan['params'] 已带 random_state → 以 plan 为准（源纪律 :87-90）
    params = plan.get("params") or {}
    effective_seed: int | None
    if "random_state" in params and params["random_state"] is not None:
        effective_seed = int(params["random_state"])
    else:
        effective_seed = seed

    results = [_run_one(name, contamination, effective_seed, allow_torch, windows)]

    for alt in plan.get("alternatives") or []:
        if not isinstance(alt, dict):
            results.append(
                DetectorRunResult(
                    detector_name=str(alt),
                    window_scores=(),
                    labels=(),
                    threshold=0.0,
                    failed=True,
                    error=f"ValueError: alternative 条目必须是 dict，实为 {type(alt).__name__}",
                )
            )
            continue
        alt_name = str(alt.get("detector_name", ""))
        alt_contamination = float(alt.get("contamination", contamination))
        alt_params = alt.get("params") or {}
        alt_seed = (
            int(alt_params["random_state"])
            if alt_params.get("random_state") is not None
            else effective_seed
        )
        results.append(
            _run_one(alt_name, alt_contamination, alt_seed, allow_torch, windows)
        )

    return results


__all__ = [
    "DETECTOR_REGISTRY",
    "DetectorRunResult",
    "DetectorUnavailableError",
    "ECODDetector",
    "IForestDetector",
    "KShapeDetector",
    "MatrixProfileDetector",
    "SpectralResidualDetector",
    "TORCH_GATED_DETECTORS",
    "accepts_random_state",
    "build_detector",
    "run_plan",
]