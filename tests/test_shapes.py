"""Task 29 验收：异常形态分类器（五类形态 + 偏好映射 + 分流）。"""

from __future__ import annotations

import pytest

from energy_detect.engine.shapes import (
    SHAPES,
    SHAPE_DETECTOR_PREFERENCE,
    ShapeResult,
    classify_shape,
    route_after_shape,
)

KNOWN_DETECTORS = {"matrix_profile", "kshape", "spectral_residual", "iforest", "ecod"}


class TestFiveShapes:
    def test_constant(self):
        r = classify_shape([5000.0] * 8, baseline_mean=5000.0, baseline_spread=200.0)
        assert r.shape == "constant"
        assert 0.0 <= r.confidence <= 1.0
        assert r.detail

    def test_spike(self):
        values = [5000.0] * 7 + [9000.0]
        r = classify_shape(values, baseline_mean=5000.0, baseline_spread=200.0)
        assert r.shape == "spike"

    def test_step(self):
        values = [5000.0] * 6 + [7500.0] * 2
        r = classify_shape(values, baseline_mean=5000.0, baseline_spread=200.0)
        assert r.shape == "step"

    def test_drift(self):
        # 线性渐变 5000→6500：总变化显著、无单点突变、尾段不保持（渐变）
        values = [5000.0 + i * (1500.0 / 7) for i in range(8)]
        r = classify_shape(values, baseline_mean=5000.0, baseline_spread=200.0)
        assert r.shape == "drift"

    def test_outlier_cluster(self):
        # 两个邻近点大幅偏离后回归基线
        values = [5000.0] * 5 + [7200.0, 7400.0, 5100.0]
        r = classify_shape(values, baseline_mean=5000.0, baseline_spread=200.0)
        assert r.shape == "outlier_cluster"

    def test_none(self):
        values = [5000.0, 5100.0, 4900.0, 5050.0, 4950.0, 5000.0]
        r = classify_shape(values, baseline_mean=5000.0, baseline_spread=200.0)
        assert r.shape == "none"

    def test_short_window_is_none(self):
        r = classify_shape([5000.0, 9000.0], baseline_mean=5000.0, baseline_spread=200.0)
        assert r.shape == "none"
        assert "不足" in r.detail

    def test_zero_spread_fallback_no_div_zero(self):
        # spread=0 时用 |mean|×1% 兜底，不除零
        r = classify_shape([5000.0] * 8, baseline_mean=5000.0, baseline_spread=0.0)
        assert r.shape == "constant"


class TestPreferenceMapping:
    def test_every_shape_has_preference_except_none(self):
        for shape in SHAPES:
            pref = SHAPE_DETECTOR_PREFERENCE[shape]
            if shape == "none":
                assert pref == ()
            else:
                assert pref, f"{shape} 的偏好映射为空"

    def test_preference_members_are_known_detectors(self):
        for shape, pref in SHAPE_DETECTOR_PREFERENCE.items():
            for name in pref:
                assert name in KNOWN_DETECTORS, f"{shape} 偏好含未知检测器 {name}"

    def test_classify_result_carries_preference(self):
        r = classify_shape([5000.0] * 6 + [7500.0] * 2, 5000.0, 200.0)
        assert r.detector_preference == SHAPE_DETECTOR_PREFERENCE["step"]

    def test_shape_vocabulary_matches_gold(self):
        # 与金标准 expected_anomaly_type 的形态族对齐（step/drift/constant/spike/outlier_cluster）
        assert set(SHAPES) == {"step", "drift", "constant", "spike", "outlier_cluster", "none"}


class TestRouteAfterShape:
    def test_constant_routes_to_fault_check(self):
        r = classify_shape([5000.0] * 8, 5000.0, 200.0)
        assert route_after_shape(r, has_change_record=False) == "fault_check"
        assert route_after_shape(r, has_change_record=True) == "fault_check"

    def test_step_with_change_record_routes_to_change_check(self):
        r = classify_shape([5000.0] * 6 + [7500.0] * 2, 5000.0, 200.0)
        assert route_after_shape(r, has_change_record=True) == "change_check"

    def test_step_without_change_record_routes_to_detect(self):
        r = classify_shape([5000.0] * 6 + [7500.0] * 2, 5000.0, 200.0)
        assert route_after_shape(r, has_change_record=False) == "detect"

    def test_other_shapes_route_to_detect(self):
        values_by_shape = {
            "spike": [5000.0] * 7 + [9000.0],
            "drift": [5000.0 + i * (1500.0 / 7) for i in range(8)],
            "outlier_cluster": [5000.0] * 5 + [7200.0, 7400.0, 5100.0],
            "none": [5000.0, 5100.0, 4900.0, 5050.0, 4950.0, 5000.0],
        }
        for shape, values in values_by_shape.items():
            r = classify_shape(values, 5000.0, 200.0)
            assert r.shape == shape
            assert route_after_shape(r, has_change_record=True) == "detect"


class TestShapeResultValidation:
    def test_unknown_shape_rejected(self):
        with pytest.raises(ValueError):
            ShapeResult("spiral", 0.5, ())