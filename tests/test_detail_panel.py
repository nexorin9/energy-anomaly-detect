"""Task 43 验收：详情面板接真实判定数据（离屏 Qt）。

断言：折线点数与窗口一致、z 分条降序、证据行与判定一致、上期往次结论
与坏表分流提示同屏显示、source_row 点回抄表原表行内容。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime, timedelta

import pytest

from energy_detect.models import CN_TZ, EvidenceRow, MeterReading, Verdict
from energy_detect.ui.detail_panel import (
    EVIDENCE_COLUMNS,
    Contribution,
    DetailPanel,
)

pytestmark = pytest.mark.usefixtures("qapp")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _readings(n: int = 8) -> list[MeterReading]:
    out = []
    base = datetime(2026, 3, 28, 8, 0, tzinfo=CN_TZ)
    for i in range(n):
        value = 5000.0 if i < n - 1 else 7500.0  # 末点阶跃偏高
        out.append(
            MeterReading(
                meter_id="E-M-201", building_code="门诊𬭸楼", dept_code="KF-01",
                energy_type="electric", unit="kWh", read_ts=base + timedelta(days=30 * i),
                cum_value=40000.0 + 5000.0 * (i + 1), period_value=value,
                multiplier=1.0, status="normal", source_row=101 + i,
            )
        )
    return out


def _verdict(readings: list[MeterReading]) -> Verdict:
    current = readings[-1]
    return Verdict(
        meter_id=current.meter_id, building_code=current.building_code,
        dept_code=current.dept_code, energy_type=current.energy_type,
        unit=current.unit, period=current.period, read_ts=current.read_ts,
        current_value=current.period_value, baseline_mean=5000.0,
        baseline_periods=tuple(r.period for r in readings[:-1]),
        dev_ratio=0.5, dev_pct=50.0, direction="high", threshold=0.30,
        detector_name="spectral_residual", source_row=current.source_row,
        evidence_rows=tuple(
            EvidenceRow(
                ts=r.read_ts, value=r.period_value, baseline=5000.0,
                z=(round((r.period_value - 5000.0) / 200.0, 2) if r.period_value != 5000.0 else -0.1),
                source_row=r.source_row,
            )
            for r in readings
        ),
        outcome="anomaly", shape="step",
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
    )


class TestChartAndDirection:
    def test_chart_point_count_matches_window(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        panel.set_assessment(_verdict(readings), readings=readings)
        # 折线点数与窗口（读数序列）一致
        assert panel.chart.point_count == len(readings)

    def test_direction_and_deviation_label(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        panel.set_assessment(_verdict(readings), readings=readings)
        assert panel.direction.direction == "high"
        assert "偏高" in panel.deviation_label.text()
        assert "+50.0%" in panel.deviation_label.text()

    def test_chart_renders_without_crash(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        panel.set_assessment(_verdict(readings), readings=readings)
        panel.resize(420, 600)
        panel.show()
        pixmap = panel.grab()
        assert pixmap.width() > 0 and pixmap.height() > 0


class TestContributionBars:
    def test_z_bars_descending(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        panel.set_assessment(_verdict(readings), readings=readings)
        items = panel.contributions.items
        # 按 |z| 降序
        abs_z = [abs(it.z) for it in items]
        assert abs_z == sorted(abs_z, reverse=True)
        # 中文窗口标签
        assert items and items[0].label.startswith("窗口第")

    def test_contribution_count_matches_non_null_z(self, qapp):
        panel = DetailPanel()
        readings = _readings(6)
        verdict = _verdict(readings)
        panel.set_assessment(verdict, readings=readings)
        expected = sum(1 for r in verdict.evidence_rows if r.z is not None)
        assert len(panel.contributions.items) == expected


class TestEvidenceTable:
    def test_evidence_rows_match_assessment(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        verdict = _verdict(readings)
        panel.set_assessment(verdict, readings=readings)
        rows = panel.evidence.model.rows()
        assert len(rows) == len(verdict.evidence_rows)
        # 列齐备（ts/value/baseline/z/source_row）
        assert [c.key for c in EVIDENCE_COLUMNS] == ["ts", "value", "baseline", "z", "source_row"]
        # 证据行与判定一致（source_row 可点回）
        assert [r["source_row"] for r in rows] == [e.source_row for e in verdict.evidence_rows]

    def test_source_row_click_shows_original_row(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        panel.set_assessment(_verdict(readings), readings=readings)
        # 点击 source_row=108（末行）→ 显示对应抄表原表行内容
        panel.show_source_row(108)
        text = panel.source_row_detail.text()
        assert "108" in text
        assert "E-M-201" in text
        assert "7500.0" in text  # 末点本期用量
        assert panel.source_row_detail.isVisible() or not panel.source_row_detail.isHidden()

    def test_source_row_missing_reading_noted(self, qapp):
        panel = DetailPanel()
        readings = _readings(4)
        panel.set_assessment(_verdict(readings), readings=readings)
        panel.show_source_row(9999)
        assert "无对应抄表行" in panel.source_row_detail.text()


class TestPastConclusionAndFaultHint:
    def test_past_conclusion_shown(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        panel.set_assessment(
            _verdict(readings), readings=readings,
            past_conclusion="上次确认为夜间空调常开（2026-09-05，巡检-李某）",
        )
        assert panel.past_conclusion_label.isVisible() or not panel.past_conclusion_label.isHidden()
        assert "夜间空调常开" in panel.past_conclusion_label.text()

    def test_fault_hint_shown(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        panel.set_assessment(
            _verdict(readings), readings=readings,
            fault_hint="恒值挂账：末段 3 期数值恒定（R10 不进待核查队列）",
        )
        assert panel.fault_hint_label.isVisible() or not panel.fault_hint_label.isHidden()
        assert "恒值" in panel.fault_hint_label.text()

    def test_labels_hidden_when_empty(self, qapp):
        panel = DetailPanel()
        readings = _readings(8)
        panel.set_assessment(_verdict(readings), readings=readings)
        assert panel.past_conclusion_label.isHidden()
        assert panel.fault_hint_label.isHidden()


class TestVerdictCompat:
    def test_accepts_verdict_without_readings(self, qapp):
        """无 readings 入参时从证据行取点（Verdict/KernelAssessment 字段兼容）。"""
        panel = DetailPanel()
        verdict = _verdict(_readings(6))
        panel.set_assessment(verdict)  # readings 缺省
        assert panel.chart.point_count == len(verdict.evidence_rows)
        assert len(panel.evidence.model.rows()) == len(verdict.evidence_rows)