"""主屏灰度骨架的离屏测试。

覆盖三件事：

1. **结构**：三栏主屏的列标题、列数、队列与证据行的列定义；
2. **一屏一个主角**：全屏只允许出现一个 ``role="primary"`` 按钮，且必须
   是「确认并派单」；确认闸门未勾选时它保持禁用；
3. **组件可用**：状态卡、图标、Toast、八态预览都能在离屏环境里构造出来，
   且渲染后的 QSS 没有解析错误。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from PySide6.QtCore import Qt

from energy_detect.ui import icons
from energy_detect.ui.detail_panel import (
    EVIDENCE_COLUMNS,
    BaselineChart,
    Contribution,
    ContributionBars,
    DetailPanel,
    DirectionIndicator,
    EvidenceTable,
)
from energy_detect.ui.dispatch_panel import (
    RECEIPT_COLUMNS,
    ConfirmGate,
    DispatchActions,
    DispatchForm,
    PendingQueueView,
    ReceiptHistoryTable,
)
from energy_detect.ui.main_window import MainWindow
from energy_detect.ui.queue_table import COLUMNS, PaginationBar, QueueTable, QueueTableModel
from energy_detect.ui.theme import default_theme, to_qcolor
from energy_detect.ui.widgets import (
    EmptyState,
    ErrorState,
    LoadingState,
    PanelCard,
    StatusBadge,
    Toast,
    UIPreview,
)

pytestmark = pytest.mark.usefixtures("qapp")


@pytest.fixture(scope="module")
def qapp():
    """离屏 Qt 应用实例（整个模块共用一个）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(scope="module")
def themed_app(qapp):
    """套用项目主题的离屏应用。"""
    from energy_detect.ui.theme import apply_theme

    apply_theme(qapp, default_theme())
    return qapp


@pytest.fixture()
def window(themed_app):
    """主窗口实例。"""
    win = MainWindow()
    yield win
    win.close()
    win.deleteLater()


# --------------------------------------------------------------------- 结构
def test_main_window_has_three_columns(window) -> None:
    from PySide6.QtWidgets import QSplitter

    splitters = window.findChildren(QSplitter)
    horizontal = [s for s in splitters if s.orientation() == Qt.Orientation.Horizontal]
    assert len(horizontal) == 1, "主屏应当只有一个横向分栏"
    assert horizontal[0].count() == 3, "三栏主屏应当有三列"


def test_column_titles(window) -> None:
    assert window.pending_card.title_label.text() == "本班异常"
    assert window.dispatched_card.title_label.text() == "已派单"
    assert window.checked_card.title_label.text() == "已核查"


def test_page_header_shows_machine_notice(window) -> None:
    from PySide6.QtWidgets import QLabel

    notices = [
        label.text()
        for label in window.findChildren(QLabel)
        if label.property("role") == "notice"
    ]
    assert notices, "页头必须有「机器初判 · 待人工复核」提示条"
    assert any("待人工复核" in text for text in notices)


def test_queue_columns_match_spec() -> None:
    titles = [spec.title for spec in COLUMNS]
    assert titles == ["表计", "楼栋", "期间", "偏离幅度", "方向", "形态", "异常度"]
    numeric = [spec.title for spec in COLUMNS if spec.numeric]
    assert numeric == ["偏离幅度"], "偏离幅度是数值列，应右对齐并用等宽字体"


def test_queue_model_skeleton_then_real_rows() -> None:
    model = QueueTableModel()
    assert model.skeleton is True
    assert model.rowCount() == model.skeleton_rows > 0
    assert model.columnCount() == len(COLUMNS)

    model.set_rows([{"meter_id": "E-M-201", "building_code": "住院部", "period": "2026-10"}])
    assert model.skeleton is False
    assert model.rowCount() == 1
    index = model.index(0, 0)
    assert model.data(index) == "E-M-201"


def test_evidence_and_receipt_columns() -> None:
    assert [spec.title for spec in EVIDENCE_COLUMNS] == ["时间", "实测值", "基线", "z", "源行号"]
    assert [spec.title for spec in RECEIPT_COLUMNS] == ["工单号", "派单时间", "当前状态", "核查人"]


def test_pagination_bar_page_bounds() -> None:
    bar = PaginationBar(page_size=50)
    bar.set_total(120)
    assert bar.page_count == 3
    bar.go_to_page(2)
    assert bar.page == 2
    bar.go_to_page(99)
    assert bar.page == 3, "页码不得超过总页数"
    bar.go_to_page(0)
    assert bar.page == 1, "页码不得小于 1"
    assert bar.prev_button.isEnabled() is False, "第 1 页没有上一页"
    assert bar.next_button.isEnabled() is True


# ------------------------------------------------------------- 一屏一个主角
def test_only_one_primary_button(window) -> None:
    primary = window.primary_buttons()
    assert len(primary) == 1, f"同屏出现了 {len(primary)} 个主按钮"
    assert primary[0].text() == "确认并派单"


def test_primary_button_gated_by_review_checkbox(window) -> None:
    gate = window.dispatch_actions.gate
    button = window.dispatch_actions.dispatch_button

    assert isinstance(gate, ConfirmGate)
    assert button.isEnabled() is False, "未勾选人工复核时不允许派单"

    gate.set_confirmed(True)
    assert button.isEnabled() is True

    gate.set_confirmed(False)
    assert button.isEnabled() is False


def test_other_buttons_are_not_primary(window) -> None:
    assert window.dispatch_actions.reject_button.property("role") is None
    assert window.dispatch_actions.draft_button.property("role") == "ghost"


# ------------------------------------------------------------------- 组件可用
def test_detail_panel_accepts_series_and_contributions() -> None:
    panel = DetailPanel()
    panel.chart.set_series([100.0, 112.0, 138.0], [100.0, 100.0, 100.0], direction="high")
    assert panel.chart.point_count == 3

    panel.contributions.set_contributions(
        [Contribution("工作日 19:00-23:00", 2.4), Contribution("周末 白天", 0.6)]
    )
    assert [item.z for item in panel.contributions.items] == [2.4, 0.6]
    assert panel.contributions.items[0].label == "工作日 19:00-23:00"


def test_direction_indicator_labels() -> None:
    indicator = DirectionIndicator()
    indicator.set_direction("high")
    assert indicator.label.text() == "偏高"
    indicator.set_direction("low")
    assert indicator.label.text() == "偏低"


def test_dispatch_form_summary_fields() -> None:
    form = DispatchForm()
    form.set_summary("E-M-201", "2026-10", "+47.1%", "偏高", "阶跃")
    assert form.meter_label.text() == "E-M-201"
    assert form.deviation_label.text() == "+47.1%"


def test_evidence_and_receipt_tables_accept_rows() -> None:
    evidence = EvidenceTable()
    evidence.set_rows([{"ts": "2026-10-01 19:00", "value": 138.0, "source_row": 16}])
    assert evidence.model.rowCount() == 1

    receipts = ReceiptHistoryTable()
    receipts.set_rows([{"work_order_no": "WO-2026-0001", "status": "已派单"}])
    assert receipts.model.rowCount() == 1


def test_pending_queue_lists_entries() -> None:
    queue = PendingQueueView()
    queue.set_entries(["E-M-203 · 2026-10 · 重试 3 次未成功"])
    assert queue.count() == 1


def test_state_cards_render() -> None:
    empty = EmptyState()
    assert "设置" in empty.action_button.text() or "数据源" in empty.description_label.text()
    assert empty.property("state") == "empty"

    error = ErrorState()
    assert error.property("state") == "error"

    loading = LoadingState()
    assert loading.property("state") == "loading"
    assert loading.progress.minimum() == 0 and loading.progress.maximum() == 0


def test_status_badge_maps_roles() -> None:
    badge = StatusBadge("偏高", "warning")
    assert badge.property("role") == "badgeWarning"
    badge.set_kind("danger")
    assert badge.property("role") == "badgeDanger"


def test_toast_can_be_shown(window) -> None:
    toast = Toast.show_toast(window, "已提交 1 张核查单", kind="success")
    assert toast.property("kind") == "success"
    assert "核查单" in toast.message_label.text()
    toast.close_toast()


def test_panel_card_count_badge() -> None:
    card = PanelCard("本班异常", "待核查队列")
    card.set_count(3, "warning")
    assert card.count_badge.text() == "3"
    assert card.count_badge.property("role") == "badgeWarning"


# ------------------------------------------------------------------- 八态预览
@pytest.mark.parametrize("state", UIPreview.STATES)
def test_preview_supports_all_eight_states(state: str) -> None:
    preview = UIPreview()
    preview.set_state(state)
    assert preview.state == state


def test_preview_rejects_unknown_state() -> None:
    preview = UIPreview()
    with pytest.raises(ValueError):
        preview.set_state("不存在的状态")


# --------------------------------------------------------------------- 图标
def test_icon_assets_present() -> None:
    names = icons.icon_names()
    assert len(names) >= 15, "图标子集过少"
    for required in ("check", "close", "warning", "error", "info", "inbox", "trending_up"):
        assert required in names, f"缺图标：{required}"


def test_qt_resource_is_registered() -> None:
    assert icons.resource_ready() is True, "QSS 里的 :/icons/… 引用需要已编译的资源模块"
    from PySide6.QtCore import QFile

    assert QFile(":/icons/check.svg").exists()


def test_icon_pixmap_is_tinted_and_sized() -> None:
    from PySide6.QtGui import QColor

    theme = default_theme()
    pixmap = icons.icon_pixmap("warning", QColor(theme.value("semantic.warning")), 20)
    assert pixmap.width() == 40  # 2x 位图
    assert not pixmap.isNull()


# ----------------------------------------------------------------- 样式合规
def test_rendered_qss_parses_and_has_no_placeholder(themed_app, capfd) -> None:
    from energy_detect.ui.theme import load_theme

    loaded = load_theme(default_theme().directory)
    assert "{{" not in loaded.qss
    noise = " ".join(capfd.readouterr())
    assert "Could not parse stylesheet" not in noise
    assert "Unknown property" not in noise


def test_tokens_have_skeleton_and_state_colors() -> None:
    theme = default_theme()
    assert theme.value("color.skeleton-bar")
    assert to_qcolor(theme, "color.skeleton-bar").isValid()
    for key in ("semantic.warning", "semantic.info", "semantic.danger", "semantic.success"):
        assert to_qcolor(theme, key).isValid()


def test_ui_source_has_no_bare_hex() -> None:
    """界面代码里不得出现裸色值（颜色一律走令牌）。"""
    import re
    from pathlib import Path

    ui_dir = Path(__file__).resolve().parents[1] / "src" / "energy_detect" / "ui"
    pattern = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
    offenders = []
    for path in sorted(ui_dir.glob("*.py")):
        if path.name == "icons_rc.py":
            continue  # 编译产物
        hits = pattern.findall(path.read_text(encoding="utf-8"))
        if hits:
            offenders.append(f"{path.name}:{len(hits)}")
    assert not offenders, f"界面代码出现裸色值：{offenders}"
