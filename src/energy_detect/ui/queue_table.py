"""异常队列表格容器：QTableView + QAbstractTableModel + 自绘 delegate + 分页。

本任务只落**灰度骨架**
----------------------
骨架阶段表格里没有真实判定数据，delegate 画的是占位骨架条——这是骨架屏
（skeleton screen）的做法：用户一进主屏就能看清「表里会有哪些列、每列大概
多宽、值往左还是往右对齐」，而不是对着空表格发愣。

后续任务（id 13）接真实判定数据时，做法是：

* 用 ``QueueTableModel.set_rows()`` 灌入真实行，``skeleton`` 自动翻成 ``False``；
* delegate 换成画异常度条、方向徽标、状态徽标的那一套；
* 排序与分页在真实行到位后再打开。

分工
----
* :class:`QueueTableModel` —— 列定义 + 行数据（现在是空的）；
* :class:`SkeletonDelegate` —— 骨架屏占位绘制（真实模式回落到父类绘制）；
* :class:`PaginationBar` —— 分页条；
* :class:`QueueTable` —— 把上面三者组装成一张可用的表。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .theme import Theme, default_theme, font_families, to_qcolor

__all__ = [
    "COLUMNS",
    "ColumnSpec",
    "DIRECTION_LABELS",
    "SHAPE_LABELS",
    "SORTABLE_KEYS",
    "PaginationBar",
    "QueueDelegate",
    "QueuePanel",
    "QueueTable",
    "QueueTableModel",
    "SkeletonDelegate",
    "verdict_rows_from",
]


@dataclass(frozen=True)
class ColumnSpec:
    """一列的规格：键、标题、宽度、是否数值列、占位形态。"""

    key: str
    title: str
    width: int
    numeric: bool = False
    kind: str = "text"  # text | number | badge | bar


#: 异常队列的列定义（与核查单字段一一对应）。
COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("meter_id", "表计", 124),
    ColumnSpec("building_code", "楼栋", 104),
    ColumnSpec("period", "期间", 80),
    ColumnSpec("dev_ratio", "偏离幅度", 92, numeric=True),
    ColumnSpec("direction", "方向", 72, kind="badge"),
    ColumnSpec("shape", "形态", 82, kind="badge"),
    ColumnSpec("severity", "异常度", 116, kind="bar"),
)

#: 骨架屏里行占位宽度的固定序列，让占位条看起来像长短不一的文本。
_WIDTH_PATTERN = (0.92, 0.66, 0.84, 0.52, 0.78, 0.60, 0.88, 0.48, 0.72, 0.56)

#: 方向 / 形态的中文标签（与金标准词表对齐）
DIRECTION_LABELS = {"high": "偏高", "low": "偏低", "": "—"}
SHAPE_LABELS = {
    "step": "阶跃", "step_up": "阶跃", "step_down": "阶跃",
    "drift": "漂移", "constant": "恒值", "spike": "尖峰",
    "outlier_cluster": "离群团", "none": "偏离", "": "偏离",
    "deviation_high": "偏离", "deviation_low": "偏离",
}

#: 可排序的三列（异常度 / 期间 / 表计）——排序结果稳定可复现
SORTABLE_KEYS = ("severity", "period", "meter_id")


def verdict_rows_from(assessments: Sequence[Any]) -> list[dict[str, Any]]:
    """把判定结果（KernelAssessment / Verdict）转成队列表格行。

    行键与 :data:`COLUMNS` 一一对应，另含 ``severity``（异常度 = |偏离幅度|，
    供异常度条与排序）与 ``status``（状态徽标文案）。**表格只消费已落库的
    判定，不重新判定**。
    """
    rows: list[dict[str, Any]] = []
    for item in assessments:
        # KernelAssessment 与 Verdict 字段同名兼容
        get = item.__dict__.get if hasattr(item, "__dict__") else (lambda k, d=None: getattr(item, k, d))
        meter_id = getattr(item, "meter_id", "")
        if not meter_id:
            continue
        dev_ratio = getattr(item, "dev_ratio", None)
        dev_ratio = float(dev_ratio) if dev_ratio is not None else 0.0
        direction = getattr(item, "direction", "") or ""
        shape = getattr(item, "shape", "") or ""
        outcome = getattr(item, "outcome", "anomaly")
        rows.append(
            {
                "meter_id": meter_id,
                "building_code": getattr(item, "building_code", ""),
                "period": getattr(item, "period", ""),
                "dev_ratio": dev_ratio,
                "direction": direction,
                "shape": shape,
                "severity": abs(dev_ratio),
                "status": "待核查" if outcome == "anomaly" else str(outcome),
                "source_row": getattr(item, "source_row", 0),
            }
        )
    return rows


class QueueTableModel(QAbstractTableModel):
    """异常队列的表格模型。

    ``skeleton`` 为真时，行数由 :attr:`skeleton_rows` 决定，``data()`` 对
    表体一律返回空——由 delegate 画骨架条。真实数据到位后调用
    :meth:`set_rows`，``skeleton`` 自动关闭。
    """

    def __init__(
        self,
        columns: Sequence[ColumnSpec] = COLUMNS,
        skeleton_rows: int = 9,
        page_size: int = 50,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._columns = tuple(columns)
        self._all_rows: list[dict[str, Any]] = []
        self._skeleton = True
        self._skeleton_rows = max(skeleton_rows, 0)
        self._page_size = max(page_size, 1)
        self._page = 1

    # ------------------------------------------------------------------ 基本接口
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        if self._skeleton:
            return self._skeleton_rows
        return len(self._visible_rows())

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._columns)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # noqa: N802
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(self._columns):
                return self._columns[section].title
            return None
        return section + 1

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        if self._skeleton:
            return None  # 骨架模式下由 delegate 画占位条
        visible = self._visible_rows()
        if index.row() >= len(visible):
            return None
        row = visible[index.row()]
        spec = self._columns[index.column()]
        value = row.get(spec.key, "")
        if role == Qt.ItemDataRole.DisplayRole:
            if spec.key == "dev_ratio" and isinstance(value, (int, float)):
                return f"{value * 100:+.1f}%"
            if spec.key == "direction":
                return DIRECTION_LABELS.get(str(value), "—")
            if spec.key == "shape":
                return SHAPE_LABELS.get(str(value), "偏离")
            return "" if value is None else str(value)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if spec.numeric:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.FontRole and spec.numeric:
            # 数值列等宽数字（tabular-nums 的 Qt 等效做法：等宽字体）
            from PySide6.QtGui import QFont

            from .theme import font_families

            font = QFont()
            font.setFamilies(font_families(self._theme_for_font(), "font.mono"))
            return font
        return None

    def _theme_for_font(self):
        from .theme import default_theme

        return default_theme()

    def _visible_rows(self) -> list[dict[str, Any]]:
        start = (self._page - 1) * self._page_size
        return self._all_rows[start:start + self._page_size]

    # ------------------------------------------------------------------ 骨架与真实数据
    @property
    def skeleton(self) -> bool:
        """当前是否处于骨架屏模式。"""
        return self._skeleton

    @property
    def skeleton_rows(self) -> int:
        return self._skeleton_rows

    @property
    def columns(self) -> tuple[ColumnSpec, ...]:
        return self._columns

    @property
    def page(self) -> int:
        return self._page

    @property
    def page_size(self) -> int:
        return self._page_size

    @property
    def page_count(self) -> int:
        if not self._all_rows:
            return 1
        return (len(self._all_rows) + self._page_size - 1) // self._page_size

    def column_spec(self, column: int) -> ColumnSpec:
        return self._columns[column]

    def set_rows(self, rows: Sequence[dict[str, Any]]) -> None:
        """灌入真实判定行（全量持有，按页展示），回到第 1 页。"""
        self.beginResetModel()
        self._all_rows = list(rows)
        self._skeleton = False
        self._page = 1
        self.endResetModel()

    def clear_rows(self) -> None:
        """清空真实行，回到骨架屏模式。"""
        self.beginResetModel()
        self._all_rows = []
        self._skeleton = True
        self._page = 1
        self.endResetModel()

    def set_page(self, page: int) -> None:
        """翻页（分页条驱动）；越界夹紧。"""
        target = max(1, min(page, self.page_count))
        if target == self._page:
            return
        self._page = target
        self.layoutChanged.emit()

    def rows(self) -> list[dict[str, Any]]:
        """全量行（分页总数以此为准）。"""
        return list(self._all_rows)

    def row_at(self, row: int) -> dict[str, Any]:
        """当前页内某行的原始数据（delegate 真实绘制用）。"""
        visible = self._visible_rows()
        if 0 <= row < len(visible):
            return visible[row]
        return {}

    def max_severity(self) -> float:
        """全量行中的最大异常度（异常度条按比例缩放的分母）。"""
        if not self._all_rows:
            return 0.0
        return max(float(r.get("severity", 0.0) or 0.0) for r in self._all_rows)

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:  # noqa: N802
        """按列稳定排序（异常度 / 期间 / 表计三列可排序，结果可复现）。

        Python 的 ``sorted`` 是稳定排序：同值行保持原有相对顺序，
        排序结果可复现。排序作用于全量行，翻页在排序后的结果上进行。
        """
        if self._skeleton or not (0 <= column < len(self._columns)):
            return
        key = self._columns[column].key
        if key not in SORTABLE_KEYS:
            return  # 仅 异常度/期间/表计 三列可排序
        reverse = order == Qt.SortOrder.DescendingOrder
        if key == "severity" or key == "dev_ratio":
            self._all_rows.sort(key=lambda r: float(r.get(key, 0.0) or 0.0), reverse=reverse)
        else:
            self._all_rows.sort(key=lambda r: str(r.get(key, "")), reverse=reverse)
        self._page = 1
        self.layoutChanged.emit()


class SkeletonDelegate(QStyledItemDelegate):
    """骨架屏绘制：每列按自身形态画灰度占位。

    真实模式下（``model.skeleton`` 为假）自动回落到父类绘制，因此后续任务
    换成真实 delegate 时，本类不会误画占位条。
    """

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        model = index.model()
        if not getattr(model, "skeleton", False):
            super().paint(painter, option, index)
            return

        self._paint_placeholder(painter, option, index)

    def _paint_placeholder(self, painter: QPainter, option, index: QModelIndex) -> None:
        from PySide6.QtCore import QRectF

        theme = self._theme
        bar = to_qcolor(theme, "color.skeleton-bar")
        track = to_qcolor(theme, "color.surface-alt")
        rect: QRect = option.rect

        # 选中行底色由视图自己画，这里只补占位条。
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)

        spec: ColumnSpec = index.model().column_spec(index.column())
        pad = 8
        row = index.row()
        ratio = _WIDTH_PATTERN[row % len(_WIDTH_PATTERN)]

        if spec.kind == "badge":
            width = min(rect.width() - 2 * pad, 56)
            height = 18
            box = QRectF(
                rect.x() + (rect.width() - width) / 2,
                rect.y() + (rect.height() - height) / 2,
                width,
                height,
            )
            painter.setBrush(track)
            painter.drawRoundedRect(box, height / 2, height / 2)
            painter.setBrush(bar)
            inner = box.adjusted(4, 4, -4, -4)
            painter.drawRoundedRect(inner, inner.height() / 2, inner.height() / 2)
        elif spec.kind == "bar":
            height = 6
            box = QRectF(
                rect.x() + pad,
                rect.y() + (rect.height() - height) / 2,
                max(rect.width() - 2 * pad, 1),
                height,
            )
            painter.setBrush(track)
            painter.drawRoundedRect(box, height / 2, height / 2)
            fill = QRectF(box)
            fill.setWidth(box.width() * 0.55)
            painter.setBrush(bar)
            painter.drawRoundedRect(fill, height / 2, height / 2)
        elif spec.numeric:
            width = max((rect.width() - 2 * pad) * 0.45, 8)
            height = 10
            box = QRectF(
                rect.right() - pad - width,
                rect.y() + (rect.height() - height) / 2,
                width,
                height,
            )
            painter.setBrush(bar)
            painter.drawRoundedRect(box, 3, 3)
        else:
            width = max((rect.width() - 2 * pad) * ratio, 8)
            height = 10
            box = QRectF(
                rect.x() + pad,
                rect.y() + (rect.height() - height) / 2,
                width,
                height,
            )
            painter.setBrush(bar)
            painter.drawRoundedRect(box, 3, 3)

        painter.restore()


class QueueDelegate(SkeletonDelegate):
    """真实绘制 delegate：异常度条 / 方向徽标 / 形态徽标 / 数值等宽。

    骨架模式回落到 :class:`SkeletonDelegate` 的占位绘制；真实模式按列形态
    绘制——``bar`` 列画异常度条（条长按偏离倍数，颜色走语义四色），
    ``badge`` 列画方向/形态徽标（底色 soft 档、文字实色档，全部取自
    ``design-system/tokens.json`` 的 ``semantic.*``），其余列回落到父类的
    文本/数值绘制（对齐与等宽字体由 model 的 TextAlignment/FontRole 提供）。
    """

    #: 方向徽标语义色（偏高=需关注→warning；偏低=疑似表计问题→info）
    _DIRECTION_SEMANTIC = {"high": "warning", "low": "info"}

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        model = index.model()
        if getattr(model, "skeleton", False):
            super().paint(painter, option, index)
            return
        spec: ColumnSpec = model.column_spec(index.column())
        if spec.kind == "bar":
            self._paint_severity_bar(painter, option, index, model)
        elif spec.kind == "badge":
            self._paint_badge(painter, option, index, model, spec.key)
        else:
            super().paint(painter, option, index)

    def _paint_severity_bar(self, painter: QPainter, option, index: QModelIndex,
                            model: QueueTableModel) -> None:
        from PySide6.QtCore import QRectF

        theme = self._theme
        row = model.row_at(index.row())
        severity = float(row.get("severity", 0.0) or 0.0)
        max_sev = model.max_severity() or 1.0
        ratio = min(severity / max_sev, 1.0)
        rect: QRect = option.rect
        pad = 8
        # 超过阈值 1.5 倍 → danger，否则 warning（语义四色，不写裸色值）
        threshold = float(row.get("threshold", 0.30) or 0.30)
        semantic = "danger" if severity > threshold * 1.5 else "warning"
        fill_color = to_qcolor(theme, f"semantic.{semantic}")
        track = to_qcolor(theme, "color.surface-sunken")

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        bar_height = 8
        bar_width = max(rect.width() - 2 * pad - 44, 20)
        track_box = QRectF(rect.x() + pad,
                           rect.y() + (rect.height() - bar_height) / 2,
                           bar_width, bar_height)
        painter.setBrush(track)
        painter.drawRoundedRect(track_box, bar_height / 2, bar_height / 2)
        fill_box = QRectF(track_box)
        fill_box.setWidth(max(track_box.width() * ratio, 2))
        painter.setBrush(fill_color)
        painter.drawRoundedRect(fill_box, bar_height / 2, bar_height / 2)
        # 条右侧标偏离幅度（等宽数字，语义色文字）
        painter.setPen(fill_color)
        font = self.numeric_font_for(theme)
        painter.setFont(font)
        painter.drawText(
            QRectF(rect.x() + pad + bar_width + 6, rect.y(), 40, rect.height()),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            f"{severity * 100:.0f}%",
        )
        painter.restore()

    def _paint_badge(self, painter: QPainter, option, index: QModelIndex,
                     model: QueueTableModel, key: str) -> None:
        from PySide6.QtCore import QRectF

        theme = self._theme
        row = model.row_at(index.row())
        value = str(row.get(key, "") or "")
        if key == "direction":
            label = DIRECTION_LABELS.get(value, "—")
            semantic = self._DIRECTION_SEMANTIC.get(value, "neutral")
        else:  # shape
            label = SHAPE_LABELS.get(value, "偏离")
            semantic = "info" if value in ("step", "step_up", "step_down") else "neutral"
        if label == "—":
            super().paint(painter, option, index)
            return

        rect: QRect = option.rect
        pad = 6
        bg = to_qcolor(theme, f"semantic.{semantic}-soft")
        fg = to_qcolor(theme, f"semantic.{semantic}")
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        badge_w = min(rect.width() - 2 * pad, 60)
        badge_h = 20
        box = QRectF(rect.x() + (rect.width() - badge_w) / 2,
                     rect.y() + (rect.height() - badge_h) / 2,
                     badge_w, badge_h)
        painter.setBrush(bg)
        painter.drawRoundedRect(box, badge_h / 2, badge_h / 2)
        painter.setPen(fg)
        font = QFont()
        font.setFamilies(font_families(theme, "font.sans"))
        font.setPointSizeF(11.0)
        painter.setFont(font)
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()

    @staticmethod
    def numeric_font_for(theme: Theme) -> QFont:
        font = QFont()
        font.setFamilies(font_families(theme, "font.mono"))
        return font


class PaginationBar(QWidget):
    """分页条：条数说明 + 上一页 / 下一页。

    每页 50 行（``metric.table-page-size`` 令牌），页码可跳。
    """

    page_changed = Signal(int)

    def __init__(
        self,
        page_size: int = 50,
        theme: Optional[Theme] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self._page_size = page_size
        self._total = 0
        self._page = 1

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.summary = QLabel("共 0 条", self)
        self.summary.setProperty("role", "panelSubtitle")
        layout.addWidget(self.summary, 1)

        self.prev_button = QPushButton("上一页", self)
        self.prev_button.setProperty("role", "ghost")
        self.prev_button.clicked.connect(lambda: self.go_to_page(self._page - 1))
        layout.addWidget(self.prev_button, 0)

        self.page_label = QLabel("第 1 / 1 页", self)
        self.page_label.setProperty("role", "panelSubtitle")
        layout.addWidget(self.page_label, 0)

        self.next_button = QPushButton("下一页", self)
        self.next_button.setProperty("role", "ghost")
        self.next_button.clicked.connect(lambda: self.go_to_page(self._page + 1))
        layout.addWidget(self.next_button, 0)

        self.refresh()

    @property
    def page_size(self) -> int:
        return self._page_size

    @property
    def page(self) -> int:
        return self._page

    @property
    def page_count(self) -> int:
        if self._total <= 0:
            return 1
        return (self._total + self._page_size - 1) // self._page_size

    def set_total(self, total: int) -> None:
        """设置总条数（骨架阶段为 0，页数固定为 1）。"""
        self._total = max(total, 0)
        self._page = min(self._page, self.page_count)
        self.refresh()

    def go_to_page(self, page: int) -> None:
        target = max(1, min(page, self.page_count))
        if target == self._page:
            return
        self._page = target
        self.refresh()
        self.page_changed.emit(target)

    def refresh(self) -> None:
        """按当前状态刷新文案与按钮可用性。"""
        self.summary.setText(f"共 {self._total} 条 · 每页 {self._page_size} 条")
        self.page_label.setText(f"第 {self._page} / {self.page_count} 页")
        self.prev_button.setEnabled(self._page > 1)
        self.next_button.setEnabled(self._page < self.page_count)


class QueueTable(QTableView):
    """异常队列表：模型 + 骨架 delegate + 分页条。

    表格是核查类产品的主界面，因此这里先钉死几件事：粘性表头、行悬停、
    数值右对齐且用等宽字体（数字不跳位）、超长文本省略号截断、超过一页
    走分页条而不是无限滚动。
    """

    def __init__(
        self,
        theme: Optional[Theme] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        page_size = int(self._theme.value("metric.table-page-size"))

        self.model = QueueTableModel(page_size=page_size, parent=self)
        self.setModel(self.model)
        # 真实绘制 delegate（骨架模式自动回落占位绘制）
        self.setItemDelegate(QueueDelegate(theme=self._theme, parent=self))

        self.setObjectName("queueTable")
        self.setProperty("numericColumns", "true")
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        vertical = self.verticalHeader()
        vertical.setVisible(False)
        vertical.setDefaultSectionSize(int(self._theme.value("size.row").replace("px", "")))

        horizontal = self.horizontalHeader()
        horizontal.setHighlightSections(False)
        horizontal.setStretchLastSection(False)
        horizontal.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        horizontal.setDefaultSectionSize(int(self._theme.value("size.row").replace("px", "")))
        for index, spec in enumerate(self.model.columns):
            self.setColumnWidth(index, spec.width)
        # 异常度 / 期间 / 表计 三列可排序（稳定可复现）；其余列点击不排序。
        # QHeaderView 无逐列可点开关，改为手动处理 sectionClicked。
        self._sortable_keys = ("severity", "period", "meter_id")
        horizontal.sectionClicked.connect(self._on_header_clicked)
        self.sortByColumn(
            [s.key for s in self.model.columns].index("severity"), Qt.SortOrder.DescendingOrder
        )

        self.pagination = PaginationBar(
            page_size=page_size,
            theme=self._theme,
            parent=self,
        )
        # 分页条驱动模型翻页（每页 50 行，页码可跳）
        self.pagination.page_changed.connect(self.model.set_page)

    def _on_header_clicked(self, index: int) -> None:
        """仅允许 异常度/期间/表计 三列排序；重复点击切换升降序。"""
        if not (0 <= index < len(self.model.columns)):
            return
        spec = self.model.columns[index]
        if spec.key not in self._sortable_keys:
            return
        horizontal = self.horizontalHeader()
        if horizontal.sortIndicatorSection() == index:
            new_order = (
                Qt.SortOrder.DescendingOrder
                if horizontal.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
        else:
            # 异常度默认降序（最异常在前），其余默认升序
            new_order = (
                Qt.SortOrder.DescendingOrder if spec.key == "severity"
                else Qt.SortOrder.AscendingOrder
            )
        horizontal.setSortIndicator(index, new_order)
        self.model.sort(index, new_order)

    def numeric_font(self) -> QFont:
        """数值列用的等宽字体。"""
        font = QFont()
        font.setFamilies(font_families(self._theme, "font.mono"))
        return font

    def mono_color(self) -> QColor:
        return to_qcolor(self._theme, "color.text-secondary")

    def set_rows(self, rows: Sequence[dict[str, Any]]) -> None:
        """灌入真实判定行并同步分页条（回到第 1 页、按异常度降序）。"""
        self.model.set_rows(rows)
        self.pagination.set_total(len(self.model.rows()))

    def clear_rows(self) -> None:
        self.model.clear_rows()
        self.pagination.set_total(0)


class QueuePanel(QWidget):
    """左栏容器：异常队列表 + 分页条；空态给下一步行动文案。"""

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        from .widgets import EmptyState

        self.table = QueueTable(theme=self._theme, parent=self)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.table.pagination, 0)

        # 空态：给下一步动作文案（「本轮没有待核查项，去设置页检查数据源」），
        # 不是一句「暂无数据」。
        self.empty_state = EmptyState(theme=self._theme, parent=self)
        self.empty_state.setVisible(False)
        layout.addWidget(self.empty_state, 1)

        self._apply_visibility()

    def set_rows(self, rows: Sequence[dict[str, Any]]) -> None:
        """灌入真实行并切换 表格/空态 可见性。"""
        self.table.set_rows(rows)
        self._apply_visibility()

    def clear_rows(self) -> None:
        self.table.clear_rows()
        self._apply_visibility()

    def _apply_visibility(self) -> None:
        total = len(self.table.model.rows())
        has_rows = total > 0
        self.table.setVisible(has_rows)
        self.table.pagination.setVisible(has_rows)
        self.empty_state.setVisible(not has_rows)
