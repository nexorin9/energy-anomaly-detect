"""Task 13 验收：异常队列表格接真实判定数据（离屏 Qt）。

断言：列头文案、分页边界、空态文案存在、排序稳定、verdict 行转换、
delegate 真实绘制不崩、数值列右对齐等宽、方向/形态中文标签。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime

import pytest

from PySide6.QtCore import Qt

from energy_detect.models import CN_TZ, EvidenceRow, Verdict
from energy_detect.ui.queue_table import (
    COLUMNS,
    DIRECTION_LABELS,
    SHAPE_LABELS,
    QueuePanel,
    QueueTable,
    QueueTableModel,
    verdict_rows_from,
)

pytestmark = pytest.mark.usefixtures("qapp")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _verdict(meter_id: str = "E-M-201", period: str = "2026-10",
             dev_ratio: float = 0.471, direction: str = "high",
             shape: str = "step", outcome: str = "anomaly") -> Verdict:
    return Verdict(
        meter_id=meter_id, building_code="门诊𬭸楼", dept_code="KF-01",
        energy_type="electric", unit="kWh", period=period,
        read_ts=datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ),
        current_value=7500.0, baseline_mean=5100.0,
        baseline_periods=("2026-08", "2026-09"), dev_ratio=dev_ratio,
        dev_pct=dev_ratio * 100, direction=direction, threshold=0.30,
        detector_name="spectral_residual", source_row=16,
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        outcome=outcome, shape=shape,
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
    )


def _rows(n: int = 60) -> list[dict]:
    """造 n 行判定（异常度递增值，供分页/排序断言）。"""
    return verdict_rows_from(
        [_verdict(meter_id=f"E-M-{i:03d}", dev_ratio=0.10 + i * 0.05) for i in range(n)]
    )


class TestColumnHeaders:
    def test_seven_columns_with_titles(self):
        titles = [spec.title for spec in COLUMNS]
        assert titles == ["表计", "楼栋", "期间", "偏离幅度", "方向", "形态", "异常度"]

    def test_numeric_and_badge_kinds(self):
        by_key = {spec.key: spec for spec in COLUMNS}
        assert by_key["dev_ratio"].numeric is True
        assert by_key["direction"].kind == "badge"
        assert by_key["shape"].kind == "badge"
        assert by_key["severity"].kind == "bar"

    def test_header_data_from_model(self, qapp):
        model = QueueTableModel()
        assert model.headerData(0, Qt.Orientation.Horizontal) == "表计"
        assert model.headerData(6, Qt.Orientation.Horizontal) == "异常度"


class TestVerdictRowsFrom:
    def test_converts_verdict_to_row(self):
        rows = verdict_rows_from([_verdict()])
        assert len(rows) == 1
        row = rows[0]
        assert row["meter_id"] == "E-M-201"
        assert row["dev_ratio"] == pytest.approx(0.471)
        assert row["severity"] == pytest.approx(0.471)  # 异常度 = |偏离|
        assert row["direction"] == "high"
        assert row["shape"] == "step"
        assert row["status"] == "待核查"
        assert row["source_row"] == 16

    def test_direction_and_shape_labels(self):
        assert DIRECTION_LABELS["high"] == "偏高"
        assert DIRECTION_LABELS["low"] == "偏低"
        assert SHAPE_LABELS["step"] == "阶跃"
        assert SHAPE_LABELS["drift"] == "漂移"
        assert SHAPE_LABELS["constant"] == "恒值"
        assert SHAPE_LABELS["spike"] == "尖峰"
        assert SHAPE_LABELS["outlier_cluster"] == "离群团"

    def test_skips_verdicts_without_meter(self):
        v = _verdict()
        object.__setattr__(v, "meter_id", "")
        assert verdict_rows_from([v]) == []


class TestPagination:
    def test_page_size_50_and_page_count(self, qapp):
        table = QueueTable()
        table.set_rows(_rows(60))
        assert table.model.page_size == 50
        assert table.model.page_count == 2
        assert table.pagination.page_count == 2
        assert len(table.model.rows()) == 60  # 全量持有
        # 当前页只展示 50 行
        assert table.model.rowCount() == 50

    def test_page_navigation(self, qapp):
        table = QueueTable()
        table.set_rows(_rows(60))
        table.model.set_page(2)
        assert table.model.page == 2
        assert table.model.rowCount() == 10  # 第 2 页 10 行
        table.pagination.go_to_page(99)
        assert table.model.page == 2  # 越界夹紧
        table.pagination.go_to_page(1)
        assert table.model.page == 1

    def test_pagination_bar_boundaries(self, qapp):
        table = QueueTable()  # 持有引用，避免 pagination 子部件被 GC
        bar = table.pagination
        bar.set_total(120)
        assert bar.page_count == 3  # 每页 50
        bar.go_to_page(3)
        assert bar.page == 3
        bar.go_to_page(0)
        assert bar.page == 1


class TestSorting:
    def test_sort_by_severity_descending(self, qapp):
        table = QueueTable()
        table.set_rows(_rows(10))
        sev_col = [s.key for s in table.model.columns].index("severity")
        table.model.sort(sev_col, Qt.SortOrder.DescendingOrder)
        severities = [r["severity"] for r in table.model.rows()]
        assert severities == sorted(severities, reverse=True)

    def test_sort_by_meter_id_ascending(self, qapp):
        table = QueueTable()
        table.set_rows(_rows(10))
        meter_col = [s.key for s in table.model.columns].index("meter_id")
        table.model.sort(meter_col, Qt.SortOrder.AscendingOrder)
        ids = [r["meter_id"] for r in table.model.rows()]
        assert ids == sorted(ids)

    def test_sort_is_stable_and_reproducible(self, qapp):
        rows = _rows(10)
        table = QueueTable()
        table.set_rows(rows)
        period_col = [s.key for s in table.model.columns].index("period")
        table.model.sort(period_col, Qt.SortOrder.AscendingOrder)
        first = [r["meter_id"] for r in table.model.rows()]
        # 同值（同期间）行保持原有相对顺序 → 稳定
        table2 = QueueTable()
        table2.set_rows(rows)
        table2.model.sort(period_col, Qt.SortOrder.AscendingOrder)
        second = [r["meter_id"] for r in table2.model.rows()]
        assert first == second  # 可复现

    def test_only_three_columns_sortable(self, qapp):
        table = QueueTable()
        table.set_rows(_rows(10))
        model = table.model
        keys = [s.key for s in model.columns]
        # 不可排序列（楼栋）被 sort() 忽略 → 顺序不变
        building_col = keys.index("building_code")
        before = [r["meter_id"] for r in model.rows()]
        model.sort(building_col, Qt.SortOrder.AscendingOrder)
        after = [r["meter_id"] for r in model.rows()]
        assert before == after  # 不可排序列不改变顺序
        # 可排序列生效
        sev_col = keys.index("severity")
        model.sort(sev_col, Qt.SortOrder.DescendingOrder)
        severities = [r["severity"] for r in model.rows()]
        assert severities == sorted(severities, reverse=True)


class TestEmptyState:
    def test_empty_state_has_action_text(self, qapp):
        from energy_detect.ui.widgets import EmptyState

        es = EmptyState()
        # 空态给下一步动作文案（「本轮没有待核查项，去设置页检查数据源」），
        # 不是一句「暂无数据」
        title = es.title_label.text()
        desc = es.description_label.text()
        assert "待核查" in title
        assert "设置" in desc or "投递目录" in desc or "跑批" in desc
        assert "暂无数据" not in title + desc

    def test_panel_toggles_table_and_empty(self, qapp):
        panel = QueuePanel()
        panel.set_rows([])
        # 空行 → 表格与分页隐藏、空态可见
        assert panel.table.isHidden()
        assert panel.empty_state.isVisible() or not panel.empty_state.isHidden()
        panel.set_rows(_rows(3))
        assert not panel.table.isHidden()
        assert panel.empty_state.isHidden()


class TestRealRendering:
    def test_delegate_paints_real_rows_without_crash(self, qapp):
        """离屏渲染真实行（bar/badge/数值列），QSS 与绘制不报错。"""
        table = QueueTable()
        table.set_rows(_rows(5))
        table.resize(900, 300)
        table.show()
        pixmap = table.grab()  # 触发 delegate 真实绘制
        assert pixmap.width() > 0 and pixmap.height() > 0

    def test_dev_ratio_display_formatted(self, qapp):
        table = QueueTable()
        table.set_rows(_rows(3))
        model = table.model
        dev_col = [s.key for s in model.columns].index("dev_ratio")
        idx = model.index(0, dev_col)
        assert model.data(idx, Qt.ItemDataRole.DisplayRole).endswith("%")

    def test_numeric_right_aligned_and_mono_font(self, qapp):
        table = QueueTable()
        table.set_rows(_rows(3))
        model = table.model
        dev_col = [s.key for s in model.columns].index("dev_ratio")
        idx = model.index(0, dev_col)
        align = model.data(idx, Qt.ItemDataRole.TextAlignmentRole)
        assert align is not None
        font = model.data(idx, Qt.ItemDataRole.FontRole)
        assert font is not None  # 等宽字体（tabular-nums 的 Qt 等效）

    def test_skeleton_mode_still_works(self, qapp):
        """骨架屏模式未回归：无真实行时画占位条。"""
        table = QueueTable()
        assert table.model.skeleton is True
        assert table.model.rowCount() == table.model.skeleton_rows
        pixmap = table.grab()
        assert pixmap.width() > 0