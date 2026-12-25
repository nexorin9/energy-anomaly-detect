"""Task 10 验收：检测器构建与执行（engine/detectors.py）。

源语义对照（只读真源，不 import）：

- ``github_ref/pyod/pyod/utils/_detector_factory.py:22-42``：种子纪律
  （只认显式声明的 random_state，**kwargs 吸收不算）；
- ``github_ref/pyod/pyod/utils/ad_engine.py:625/:677``：build_detector /
  run_detection 的结果键与「逐检测器失败不中断」；
- ``github_ref/pyod/pyod/models/base.py`` 前 120 行：fit →
  decision_scores_/labels_/threshold_ 接口形状与 contamination 校验。

合成有效性矩阵（20 正常窗 + 4 异常窗，窗长 12）：正常窗为平滑指数衰减
趋势（谱平滑、子序列自相似），四类异常窗（阶跃 / 单频 / 尖峰 / 音+噪）
数值全部高于正常窗值域——五类检测器都必须满足「异常窗分数 > 正常窗
分数」这一最低门槛。数据用固定种子生成，逐点可复现。
"""

from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta

import numpy as np
import pytest

from energy_detect.engine.detectors import (
    DETECTOR_REGISTRY,
    TORCH_GATED_DETECTORS,
    DetectorRunResult,
    DetectorUnavailableError,
    ECODDetector,
    IForestDetector,
    KShapeDetector,
    MatrixProfileDetector,
    SpectralResidualDetector,
    accepts_random_state,
    build_detector,
    run_plan,
)
from energy_detect.engine.windows import Window

#: KB 固定检测器名（status=shipped 的五类）+ 需 torch 的一类
SHIPPED_NAMES = {"kshape", "matrix_profile", "spectral_residual", "iforest", "ecod"}


# --------------------------------------------------------------------------
# 合成数据
# --------------------------------------------------------------------------


def synthetic_matrix() -> np.ndarray:
    """20 正常窗（指数衰减趋势）+ 4 异常窗（阶跃/单频/尖峰/音+噪）。"""
    rng = np.random.default_rng(7)
    width = 12
    t = np.arange(width)
    base = 4.0 * np.exp(-t / 3.0) + 0.4
    normals = np.tile(base, (20, 1)) + rng.normal(0, 0.02, (20, width))
    anomalies = np.vstack(
        [
            np.where(t < 6, 5.0, 9.0),  # 阶跃
            7.5 + 2.0 * np.sin(2 * np.pi * 4 * t / 12),  # 单频
            5.0 + np.where(t == 3, 4.0, 0.0),  # 单点尖峰
            7.5 + 1.5 * np.sin(2 * np.pi * 5 * t / 12 + 0.9)
            + 0.4 * rng.normal(0, 1, width),  # 音+噪
        ]
    )
    return np.vstack([normals, anomalies])


def make_windows(rows, meter_id: str = "M001", period: str = "2026-09") -> list[Window]:
    """把样本矩阵整成 Window 列表（start_idx/source_row 顺序对齐）。"""
    t0 = datetime(2026, 9, 1)
    windows = []
    for i, row in enumerate(rows):
        values = tuple(float(v) for v in row)
        windows.append(
            Window(
                meter_id=meter_id,
                period=period,
                window_start=t0 + timedelta(days=i),
                window_end=t0 + timedelta(days=i + len(values) - 1),
                start_idx=i,
                source_row=2 + i,
                values=values,
            )
        )
    return windows


def full_plan(main: str = "iforest", **extra) -> dict:
    plan = {
        "detector_name": main,
        "contamination": 0.1,
        "source": "test",
        "priority": "balanced",
        "alternatives": [],
    }
    plan.update(extra)
    return plan


# --------------------------------------------------------------------------
# 种子可复现（同种子两次 run_plan 分数逐点相等）
# --------------------------------------------------------------------------


def test_same_seed_scores_pointwise_equal():
    windows = make_windows(synthetic_matrix())
    plan = full_plan("iforest", alternatives=[{"detector_name": "kshape", "contamination": 0.1}])
    first = run_plan(plan, windows, seed=42)
    second = run_plan(plan, windows, seed=42)
    assert len(first) == len(second) == 2
    for r1, r2 in zip(first, second):
        assert not r1.failed and not r2.failed
        assert r1.detector_name == r2.detector_name
        # 含随机初始化的 IForest / KShape：同种子逐点相等
        assert r1.window_scores == r2.window_scores
        assert r1.labels == r2.labels
        assert r1.threshold == r2.threshold


def test_different_seeds_both_legal():
    windows = make_windows(synthetic_matrix())
    plan = full_plan("kshape")
    a = run_plan(plan, windows, seed=1)[0]
    b = run_plan(plan, windows, seed=2)[0]
    for r in (a, b):
        assert not r.failed
        assert len(r.window_scores) == 24
        assert np.all(np.isfinite(r.window_scores))
        assert set(r.labels) <= {0, 1}


def test_plan_params_random_state_wins_over_run_seed():
    """plan['params'] 已带 random_state → 以 plan 为准（源 :87-90 纪律）。"""
    windows = make_windows(synthetic_matrix())
    plan = full_plan("iforest", params={"random_state": 5})
    run_res = run_plan(plan, windows, seed=42)[0]
    direct = build_detector("iforest", 0.1, seed=5)
    direct.fit(np.array([list(w.values) for w in windows]))
    assert run_res.window_scores == tuple(float(s) for s in direct.decision_scores_)


# --------------------------------------------------------------------------
# 种子纪律：不接受 random_state 的类不塞种子
# --------------------------------------------------------------------------


def test_accepts_random_state_signature_discipline():
    # 照源 _accepts_random_state：只认显式声明，**kwargs 不算
    assert accepts_random_state(IForestDetector) is True
    assert accepts_random_state(KShapeDetector) is True
    assert accepts_random_state(ECODDetector) is False
    assert accepts_random_state(SpectralResidualDetector) is False
    assert accepts_random_state(MatrixProfileDetector) is False
    for cls, expected in [
        (IForestDetector, True),
        (KShapeDetector, True),
        (ECODDetector, False),
        (SpectralResidualDetector, False),
        (MatrixProfileDetector, False),
    ]:
        params = inspect.signature(cls.__init__).parameters
        assert ("random_state" in params) is expected


def test_deterministic_detectors_build_without_seed_arg():
    # ECOD / SpectralResidual / MatrixProfile：确定性，塞种子也不报错
    # （build_detector 按签名纪律不注入；类本身不接受该参数）
    for name in ("ecod", "spectral_residual", "matrix_profile"):
        det = build_detector(name, 0.1, seed=42)
        assert not accepts_random_state(type(det))
    det = build_detector("ecod", 0.1)  # seed=None 同样合法
    assert det.contamination == pytest.approx(0.1)


def test_run_plan_all_five_with_seed():
    windows = make_windows(synthetic_matrix())
    plan = full_plan(
        "iforest",
        alternatives=[
            {"detector_name": "ecod", "contamination": 0.1},
            {"detector_name": "spectral_residual", "contamination": 0.1},
            {"detector_name": "matrix_profile", "contamination": 0.1},
            {"detector_name": "kshape", "contamination": 0.1},
        ],
    )
    results = run_plan(plan, windows, seed=42)
    assert [r.detector_name for r in results] == [
        "iforest",
        "ecod",
        "spectral_residual",
        "matrix_profile",
        "kshape",
    ]
    assert all(not r.failed for r in results)
    assert all(len(r.window_scores) == 24 for r in results)
    assert all(r.runtime_ms >= 0.0 for r in results)


# --------------------------------------------------------------------------
# 逐检测器失败不中断整批
# --------------------------------------------------------------------------


def test_unknown_main_detector_fails_but_alternatives_produce():
    windows = make_windows(synthetic_matrix())
    plan = full_plan(
        "nonexistent",
        alternatives=[
            {"detector_name": "ecod", "contamination": 0.1},
            {"detector_name": "iforest", "contamination": 0.1},
        ],
    )
    results = run_plan(plan, windows, seed=42)
    assert len(results) == 3
    main = results[0]
    assert main.failed is True
    assert main.error  # 非空
    assert "nonexistent" in main.error
    for r in results[1:]:
        assert r.failed is False
        assert len(r.window_scores) == 24
        assert isinstance(r.threshold, float)


def test_empty_windows_all_failed_without_raising():
    plan = full_plan("iforest", alternatives=[{"detector_name": "ecod", "contamination": 0.1}])
    results = run_plan(plan, [], seed=42)  # 不抛
    assert len(results) == 2
    for r in results:
        assert r.failed is True
        assert "窗口" in r.error or "ValueError" in r.error
        assert r.window_scores == ()
        assert r.labels == ()


def test_inconsistent_window_lengths_fail_gracefully():
    windows = make_windows(synthetic_matrix())
    windows.append(
        Window(
            meter_id="M001",
            period="2026-09",
            window_start=datetime(2026, 10, 1),
            window_end=datetime(2026, 10, 3),
            start_idx=24,
            source_row=26,
            values=(1.0, 2.0, 3.0),
        )
    )
    results = run_plan(full_plan("iforest"), windows, seed=42)
    assert results[0].failed is True
    assert "窗口长度" in results[0].error


def test_partial_failure_still_produces_verifiable_artifacts():
    windows = make_windows(synthetic_matrix())
    plan = full_plan(
        "ecod",
        alternatives=[
            {"detector_name": "nonexistent", "contamination": 0.1},
            {"detector_name": "kshape", "contamination": 0.1},
        ],
    )
    results = run_plan(plan, windows, seed=42)
    ok = [r for r in results if not r.failed]
    assert len(ok) == 2
    for r in ok:
        # 其余检测器的分数与标签可核对
        assert len(r.window_scores) == len(r.labels) == 24
        assert all(isinstance(s, float) for s in r.window_scores)
        assert set(r.labels) <= {0, 1}
        assert isinstance(r.threshold, float)


# --------------------------------------------------------------------------
# time_series_od：需 torch，未启用显式报错不静默
# --------------------------------------------------------------------------


def test_time_series_od_build_raises_unavailable_with_torch_message():
    with pytest.raises(DetectorUnavailableError) as exc_default:
        build_detector("time_series_od", 0.1)
    assert "torch" in str(exc_default.value)
    # allow_torch=True 仍不可用（本轮无实现）→ 同样显式报错不静默
    with pytest.raises(DetectorUnavailableError) as exc_torch:
        build_detector("time_series_od", 0.1, allow_torch=True)
    assert "torch" in str(exc_torch.value)


def test_time_series_od_in_run_plan_records_failure_and_continues():
    windows = make_windows(synthetic_matrix())
    plan = full_plan(
        "time_series_od",
        alternatives=[{"detector_name": "ecod", "contamination": 0.1}],
    )
    results = run_plan(plan, windows, seed=42)
    assert len(results) == 2
    assert results[0].failed is True
    assert "torch" in results[0].error
    assert results[1].failed is False
    assert len(results[1].window_scores) == 24


def test_unknown_detector_build_raises_value_error_source_shape():
    with pytest.raises(ValueError, match="Unknown detector"):
        build_detector("lunarity", 0.1)


def test_contamination_validation_matches_source():
    # 照源 base.py:62-65：contamination 必须在 (0, 0.5]
    for bad in (0.0, -0.1, 0.6):
        with pytest.raises(ValueError):
            build_detector("iforest", bad)
    build_detector("iforest", 0.5)  # 边界合法


# --------------------------------------------------------------------------
# 注册表与五类检测器有效性最低门槛
# --------------------------------------------------------------------------


def test_registry_matches_kb_fixed_names():
    assert set(DETECTOR_REGISTRY) == SHIPPED_NAMES
    assert TORCH_GATED_DETECTORS == {"time_series_od"}
    assert "time_series_od" not in DETECTOR_REGISTRY


@pytest.mark.parametrize("name", sorted(SHIPPED_NAMES))
def test_five_detectors_flag_anomaly_windows_higher(name):
    """五类检测器各跑一次合成矩阵：异常窗分数必须高于正常窗。"""
    windows = make_windows(synthetic_matrix())
    result = run_plan(full_plan(name), windows, seed=42)[0]
    assert not result.failed, result.error
    scores = np.array(result.window_scores)
    normal_max = scores[:20].max()
    anomaly_min = scores[20:].min()
    assert anomaly_min > normal_max, (
        f"{name}: 异常窗最低分 {anomaly_min:.4f} 未超过正常窗最高分 {normal_max:.4f}"
    )
    assert len(result.labels) == 24
    assert set(result.labels) <= {0, 1}


def test_detector_run_result_is_frozen():
    r = DetectorRunResult("iforest", (0.1,), (0,), 0.05)
    with pytest.raises(FrozenInstanceError):
        r.threshold = 0.2  # type: ignore[misc]