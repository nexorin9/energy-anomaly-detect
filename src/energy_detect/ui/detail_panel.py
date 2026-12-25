"""详情面板容器：基线折线 + 偏离方向箭头 + 贡献 z 分条 + 证据行表。

这一栏回答的是能源岗最关心的一个问题：**为什么是它、偏向哪边**。
所以它由四块组成：

* :class:`BaselineChart` —— 自绘「基线 vs 实测」折线，看偏离发生在窗口的哪一段；
* :class:`DirectionIndicator` —— 偏离方向箭头（偏高 / 偏低），颜色 + 文字双表达；
* :class:`ContributionBars` —— 贡献特征 z 分条，按 |z| 降序，看偏离来自哪个时段；
* :class:`EvidenceTable` —— 证据行表，每行带 ``source_row``，可点回抄表原表。

骨架阶段
--------
本任务先落**灰度骨架**：没有真实数据时，图表画占位折线与占位条，证据行表
用骨架占位行代替。数据接口（``set_series`` / ``set_contributions`` /
``set_rows``）已经就位，后续任务（id 43）直接灌真实数据，不用改结构。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .queue_table import ColumnSpec, SkeletonDelegate
from .theme import Theme, default_theme, to_qcolor

__all__ = [
    "BaselineChart",
    "ContributionBars",
    "Contribution",
    "DetailPanel",
    "DirectionIndicator",
    "EVIDENCE_COLUMNS",
    "EvidenceModel",
    "EvidenceTable",
]


@dataclass(frozen=True)
class Contribution:
    """一条贡献特征：中文窗口标签 + z 分。"""

    label: str
    z: float


class BaselineChart(QWidget):
    """自绘「基线 vs 实测」折线。

    绘制约定：基线为虚线、实测为实线；窗口内偏离最大的采样点用方向箭头标出。
    没有数据时（骨架阶段）画一条占位折线，版式与真实状态一致。
    """

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self._points: list[float] = []
        self._baseline: list[float] = []
        self._direction: str = ""
        self.setMinimumHeight(124)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setObjectName("chartSurface")

    def set_series(
        self,
        points: Sequence[float],
        baseline: Sequence[float] = (),
        direction: str = "",
    ) -> None:
        """灌入窗口内的实测值与基线值。"""
        self._points = [float(v) for v in points]
        self._baseline = [float(v) for v in baseline]
        self._direction = direction
        self.update()

    @property
    def point_count(self) -> int:
        return len(self._points)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 回调命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        theme = self._theme

        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.fillRect(rect, to_qcolor(theme, "color.surface"))

        grid = to_qcolor(theme, "color.border")
        painter.setPen(QPen(grid, 1))
        for index in range(1, 4):
            y = rect.top() + rect.height() * index // 4
            painter.drawLine(rect.left(), y, rect.right(), y)

        if not self._points:
            self._paint_skeleton(painter, rect)
            painter.end()
            return

        values = list(self._points) + list(self._baseline)
        low = min(values)
        high = max(values)
        if high - low < 1e-9:
            high = low + 1.0
        span = high - low
        pad = 12

        def _to_point(index: int, value: float, count: int) -> QPointF:
            x = rect.left() + pad + (rect.width() - 2 * pad) * (
                index / max(count - 1, 1)
            )
            y = rect.bottom() - pad - (rect.height() - 2 * pad) * ((value - low) / span)
            return QPointF(x, y)

        count = len(self._points)
        if self._baseline:
            base_points = [
                _to_point(i, value, len(self._baseline))
                for i, value in enumerate(self._baseline)
            ]
            pen = QPen(to_qcolor(theme, "color.text-placeholder"), 1, Qt.PenStyle.DashLine)
            painter.setPen(pen)
            for i in range(len(base_points) - 1):
                painter.drawLine(base_points[i], base_points[i + 1])

        actual = [_to_point(i, value, count) for i, value in enumerate(self._points)]
        painter.setPen(QPen(to_qcolor(theme, "color.primary-strong"), 2))
        for i in range(len(actual) - 1):
            painter.drawLine(actual[i], actual[i + 1])
        painter.setBrush(to_qcolor(theme, "color.primary-strong"))
        painter.setPen(Qt.PenStyle.NoPen)
        for point in actual:
            painter.drawEllipse(point, 2.5, 2.5)

        self._paint_direction_arrow(painter, actual, rect)
        painter.end()

    def _paint_skeleton(self, painter: QPainter, rect) -> None:
        """骨架折线：形状是占位，不代表任何真实读数。"""
        theme = self._theme
        bar = to_qcolor(theme, "color.skeleton-bar")
        points = []
        widths = (0.72, 0.66, 0.74, 0.70, 0.76, 0.68)
        height = rect.height() * 0.28
        for index in range(len(widths)):
            x = rect.left() + rect.width() * (index + 0.5) / len(widths)
            y = rect.top() + rect.height() * 0.55 - height * widths[index]
            points.append(QPointF(x, y))
        painter.setPen(QPen(bar, 2))
        for i in range(len(points) - 1):
            painter.drawLine(points[i], points[i + 1])

    def _paint_direction_arrow(self, painter: QPainter, actual: list[QPointF], rect) -> None:
        """在偏离最大处画方向箭头（偏高朝上、偏低朝下）。"""
        if not actual or not self._direction:
            return
        theme = self._theme
        color = (
            to_qcolor(theme, "semantic.warning")
            if self._direction == "high"
            else to_qcolor(theme, "semantic.info")
        )
        top = actual[-1]
        size = 9
        if self._direction == "high":
            polygon = QPolygonF(
                [
                    QPointF(top.x(), top.y() - size),
                    QPointF(top.x() - size * 0.62, top.y()),
                    QPointF(top.x() + size * 0.62, top.y()),
                ]
            )
        else:
            polygon = QPolygonF(
                [
                    QPointF(top.x(), top.y() + size),
                    QPointF(top.x() - size * 0.62, top.y()),
                    QPointF(top.x() + size * 0.62, top.y()),
                ]
            )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawPolygon(polygon)


class DirectionIndicator(QWidget):
    """偏离方向：箭头 + 文字（颜色之外还有文字，色觉障碍也能读）。"""

    LABELS = {"high": "偏高", "low": "偏低", "": "方向待定"}

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self._direction = ""

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.arrow = _DirectionGlyph(theme=self._theme, parent=self)
        layout.addWidget(self.arrow, 0)

        self.label = QLabel("方向待定", self)
        self.label.setProperty("role", "directionText")
        layout.addWidget(self.label, 1)

    def set_direction(self, direction: str) -> None:
        """设置方向（``high`` / ``low`` / 空）。"""
        self._direction = direction
        self.arrow.set_direction(direction)
        self.label.setText(self.LABELS.get(direction, "方向待定"))

    @property
    def direction(self) -> str:
        return self._direction


class _DirectionGlyph(QWidget):
    """方向箭头的小控件（自绘，不依赖字体字形）。"""

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self._direction = ""
        self.setFixedSize(18, 18)

    def set_direction(self, direction: str) -> None:
        self._direction = direction
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 回调命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        theme = self._theme
        if self._direction == "high":
            color = to_qcolor(theme, "semantic.warning")
            polygon = QPolygonF(
                [QPointF(9, 2), QPointF(3, 14), QPointF(15, 14)]
            )
        elif self._direction == "low":
            color = to_qcolor(theme, "semantic.info")
            polygon = QPolygonF(
                [QPointF(9, 16), QPointF(3, 4), QPointF(15, 4)]
            )
        else:
            color = to_qcolor(theme, "color.text-placeholder")
            polygon = QPolygonF(
                [QPointF(9, 4), QPointF(4, 13), QPointF(14, 13)]
            )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawPolygon(polygon)
        painter.end()


class ContributionBars(QWidget):
    """贡献特征 z 分条：按 |z| 降序，条长与颜色走令牌。"""

    def __init__(
        self,
        theme: Optional[Theme] = None,
        skeleton_count: int = 3,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self._items: list[Contribution] = []
        self._skeleton_count = skeleton_count
        self.setMinimumHeight(80)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def set_contributions(self, items: Sequence[Contribution]) -> None:
        """灌入贡献特征（内部按 |z| 降序排）。"""
        self._items = sorted(items, key=lambda item: abs(item.z), reverse=True)
        self.update()

    @property
    def items(self) -> list[Contribution]:
        return list(self._items)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 回调命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        theme = self._theme
        rect = self.rect()

        if not self._items:
            self._paint_skeleton(painter, rect)
            painter.end()
            return

        label_width = 96
        value_width = 56
        row_height = max(rect.height() // max(len(self._items), 1), 22)
        peak = max(abs(item.z) for item in self._items) or 1.0
        bar_color_high = to_qcolor(theme, "semantic.warning")
        bar_color_low = to_qcolor(theme, "semantic.info")
        track_color = to_qcolor(theme, "color.surface-alt")
        text_color = to_qcolor(theme, "color.text-secondary")

        for index, item in enumerate(self._items):
            top = rect.top() + index * row_height
            painter.setPen(QPen(text_color, 1))
            painter.drawText(
                QRectF(rect.left(), top, label_width - 8, row_height),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                item.label,
            )
            track = QRectF(
                rect.left() + label_width,
                top + row_height / 2 - 5,
                max(rect.width() - label_width - value_width, 10),
                10,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(track_color)
            painter.drawRoundedRect(track, 5, 5)
            fill = QRectF(track)
            fill.setWidth(track.width() * (abs(item.z) / peak))
            painter.setBrush(bar_color_high if item.z >= 0 else bar_color_low)
            painter.drawRoundedRect(fill, 5, 5)
            painter.setPen(QPen(text_color, 1))
            painter.drawText(
                QRectF(rect.right() - value_width, top, value_width, row_height),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                f"z {item.z:+.2f}",
            )
        painter.end()

    def _paint_skeleton(self, painter: QPainter, rect) -> None:
        """骨架态：三条等长的灰度条，只占位不表达数值。"""
        theme = self._theme
        bar = to_qcolor(theme, "color.skeleton-bar")
        track = to_qcolor(theme, "color.surface-alt")
        row_height = max(rect.height() // max(self._skeleton_count, 1), 20)
        for index in range(self._skeleton_count):
            top = rect.top() + index * row_height
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(track)
            painter.drawRoundedRect(
                QRectF(rect.left() + 96, top + row_height / 2 - 5, rect.width() - 150, 10), 5, 5
            )
            painter.setBrush(bar)
            painter.drawRoundedRect(
                QRectF(rect.left() + 96, top + row_height / 2 - 5, (rect.width() - 150) * 0.5, 10),
                5,
                5,
            )


#: 证据行表的列定义
EVIDENCE_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("ts", "时间", 150),
    ColumnSpec("value", "实测值", 100, numeric=True),
    ColumnSpec("baseline", "基线", 100, numeric=True),
    ColumnSpec("z", "z", 80, numeric=True),
    ColumnSpec("source_row", "源行号", 90, numeric=True),
)


class EvidenceModel(QAbstractTableModel):
    """证据行模型（骨架阶段为空行 + 占位）。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._rows: list[dict[str, object]] = []
        self._skeleton = True
        self._skeleton_rows = 5

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return self._skeleton_rows if self._skeleton else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(EVIDENCE_COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> object:  # noqa: N802
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(EVIDENCE_COLUMNS):
                return EVIDENCE_COLUMNS[section].title
            return None
        return section + 1

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid():
            return None
        if self._skeleton:
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            row = self._rows[index.row()]
            value = row.get(EVIDENCE_COLUMNS[index.column()].key, "")
            return "" if value is None else str(value)
        if role == Qt.ItemDataRole.TextAlignmentRole:
            spec = EVIDENCE_COLUMNS[index.column()]
            if spec.numeric:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        return None

    @property
    def skeleton(self) -> bool:
        return self._skeleton

    def column_spec(self, column: int) -> ColumnSpec:
        return EVIDENCE_COLUMNS[column]

    def set_rows(self, rows: Sequence[dict[str, object]]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._skeleton = False
        self.endResetModel()

    def clear_rows(self) -> None:
        self.beginResetModel()
        self._rows = []
        self._skeleton = True
        self.endResetModel()

    def rows(self) -> list[dict[str, object]]:
        return list(self._rows)


class EvidenceTable(QTableView):
    """证据行表：每行带 ``source_row``，可点回抄表原表。"""

    source_row_activated = Signal(int)

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()

        self.model = EvidenceModel(parent=self)
        self.setModel(self.model)
        self.setItemDelegate(SkeletonDelegate(theme=self._theme, parent=self))

        self.setObjectName("evidenceTable")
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
        vertical.setDefaultSectionSize(int(self._theme.value("size.row-compact").replace("px", "")))

        horizontal = self.horizontalHeader()
        horizontal.setHighlightSections(False)
        horizontal.setStretchLastSection(False)
        for index, spec in enumerate(EVIDENCE_COLUMNS):
            self.setColumnWidth(index, spec.width)

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt 回调命名
        """单击源行号列 → 发射 source_row_activated（点回抄表原表）。

        不依赖 QTableView.cellClicked（本环境 PySide6 6.11.2 未暴露该信号），
        直接重写鼠标按下事件。
        """
        super().mousePressEvent(event)
        try:
            if event.button() != Qt.MouseButton.LeftButton:
                return
            position = event.position()
            index = self.indexAt(position.toPoint())
        except AttributeError:  # 兼容旧版 position()/pos()
            index = self.indexAt(event.pos())
        if not index.isValid():
            return
        source_row_col = [spec.key for spec in EVIDENCE_COLUMNS].index("source_row")
        if index.column() != source_row_col:
            return
        rows = self.model.rows()
        if 0 <= index.row() < len(rows):
            try:
                self.source_row_activated.emit(int(rows[index.row()].get("source_row")))
            except (TypeError, ValueError):
                pass

    def set_rows(self, rows: Sequence[dict[str, object]]) -> None:
        self.model.set_rows(rows)

    def clear_rows(self) -> None:
        self.model.clear_rows()


class DetailPanel(QWidget):
    """中栏详情容器：图表 + 方向 + 贡献条 + 证据行表。"""

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setObjectName("detailScroll")
        outer.addWidget(scroll, 1)

        content = QWidget(scroll)
        content.setObjectName("detailContent")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        chart_title = QLabel("基线 vs 实测", content)
        chart_title.setProperty("role", "panelSubtitle")
        layout.addWidget(chart_title)

        self.chart = BaselineChart(theme=self._theme, parent=content)
        layout.addWidget(self.chart)

        direction_row = QWidget(content)
        direction_layout = QHBoxLayout(direction_row)
        direction_layout.setContentsMargins(0, 0, 0, 0)
        direction_layout.setSpacing(8)
        self.direction = DirectionIndicator(theme=self._theme, parent=direction_row)
        direction_layout.addWidget(self.direction, 0)
        self.deviation_label = QLabel("偏离幅度待定", direction_row)
        self.deviation_label.setProperty("role", "panelSubtitle")
        direction_layout.addWidget(self.deviation_label, 1)
        layout.addWidget(direction_row)

        contribution_title = QLabel("偏离来自哪几段（贡献 z 分）", content)
        contribution_title.setProperty("role", "panelSubtitle")
        layout.addWidget(contribution_title)

        self.contributions = ContributionBars(theme=self._theme, parent=content)
        layout.addWidget(self.contributions)

        evidence_title = QLabel("证据行（源行号可点回抄表原表）", content)
        evidence_title.setProperty("role", "panelSubtitle")
        layout.addWidget(evidence_title)

        self.evidence = EvidenceTable(theme=self._theme, parent=content)
        self.evidence.setMinimumHeight(112)
        layout.addWidget(self.evidence, 1)

        # 源行号点回详情（点击证据行 source_row 列显示对应抄表原表行内容）
        self.source_row_detail = QLabel("", content)
        self.source_row_detail.setProperty("role", "fieldValue")
        self.source_row_detail.setWordWrap(True)
        self.source_row_detail.setVisible(False)
        layout.addWidget(self.source_row_detail, 0)

        # 上期往次结论（id 38 带出）与坏表分流提示（id 27）同屏显示
        self.past_conclusion_label = QLabel("", content)
        self.past_conclusion_label.setProperty("role", "notice")
        self.past_conclusion_label.setWordWrap(True)
        self.past_conclusion_label.setVisible(False)
        layout.addWidget(self.past_conclusion_label, 0)

        self.fault_hint_label = QLabel("", content)
        self.fault_hint_label.setProperty("role", "notice")
        self.fault_hint_label.setWordWrap(True)
        self.fault_hint_label.setVisible(False)
        layout.addWidget(self.fault_hint_label, 0)

        scroll.setWidget(content)

        self._readings_by_row: dict[int, Any] = {}
        # 证据行源行号点击 → 点回抄表原表行内容
        self.evidence.source_row_activated.connect(self.show_source_row)

    def set_assessment(
        self,
        assessment: Any,
        readings: Sequence[Any] = (),
        past_conclusion: str = "",
        fault_hint: str = "",
    ) -> None:
        """接通真实判定数据：详情面板是让能源岗「看懂为什么是异常」的地方。

        - 一张图看基线与实测的偏离方向（窗口内逐采样点，基线虚线、实测实线、
          方向箭头）；
        - 一组 z 分条看偏离来自哪个时段（|z| 降序，颜色按方向取语义色）；
        - 一列证据行点回抄表原表（source_row 可点）；
        - 同屏显示上期往次结论与坏表分流提示。

        ``assessment`` 接受 KernelAssessment 或 Verdict（字段同名兼容）。
        """
        get = lambda name, default=None: getattr(assessment, name, default)  # noqa: E731

        evidence_rows = list(get("evidence_rows", ()) or ())
        readings = list(readings or ())

        # 1. 基线 vs 实测折线（窗口内逐采样点）
        if readings:
            points = [r.period_value for r in readings]
        else:
            points = [row.value for row in evidence_rows]
        baseline_mean = get("baseline_mean", None)
        if baseline_mean is None and evidence_rows:
            baseline_mean = evidence_rows[-1].baseline
        baseline_series = (
            [float(baseline_mean)] * len(points) if baseline_mean is not None else []
        )
        self.chart.set_series(points, baseline_series, get("direction", "") or "")

        # 2. 方向 + 偏离幅度
        direction = get("direction", "") or ""
        self.direction.set_direction(direction)
        direction_zh = {"high": "偏高", "low": "偏低"}.get(direction, "")
        dev_ratio = get("dev_ratio")
        dev_pct = (float(dev_ratio) * 100) if dev_ratio is not None else 0.0
        anomaly_type = get("anomaly_type", "") or get("shape", "") or ""
        self.deviation_label.setText(
            f"偏离幅度 {dev_pct:+.1f}%（{direction_zh}）"
            + (f" · 形态 {anomaly_type}" if anomaly_type else "")
        )

        # 3. 贡献 z 分条（|z| 降序、方向语义色由 ContributionBars 内部处理）
        contributions = []
        for index, row in enumerate(evidence_rows):
            if row.z is not None:
                contributions.append(
                    Contribution(label=f"窗口第 {index + 1} 点 {row.ts.strftime('%m-%d')}", z=float(row.z))
                )
        self.contributions.set_contributions(contributions)

        # 4. 证据行表（ts/value/baseline/z/source_row）
        self.evidence.set_rows(
            [
                {
                    "ts": row.ts.strftime("%Y-%m-%d %H:%M"),
                    "value": f"{row.value:.1f}",
                    "baseline": (f"{row.baseline:.1f}" if row.baseline is not None else "—"),
                    "z": (f"{row.z:+.2f}" if row.z is not None else "—"),
                    "source_row": row.source_row,
                }
                for row in evidence_rows
            ]
        )
        self._readings_by_row = {r.source_row: r for r in readings}

        # 5. 上期往次结论 + 坏表分流提示
        if past_conclusion:
            self.past_conclusion_label.setText(f"上次核查：{past_conclusion}")
            self.past_conclusion_label.setVisible(True)
        else:
            self.past_conclusion_label.setVisible(False)
        if fault_hint:
            self.fault_hint_label.setText(f"坏表分流：{fault_hint}")
            self.fault_hint_label.setVisible(True)
        else:
            self.fault_hint_label.setVisible(False)

    def show_source_row(self, source_row: int) -> None:
        """点击 source_row 显示对应抄表原表行内容（点回原表核对）。"""
        reading = self._readings_by_row.get(source_row)
        if reading is None:
            self.source_row_detail.setText(f"源行 {source_row}：当前批次无对应抄表行")
        else:
            self.source_row_detail.setText(
                f"源行 {source_row}：{reading.meter_id} {reading.building_code} "
                f"{reading.read_ts.strftime('%Y-%m-%d')} 表底 {reading.cum_value:.1f} "
                f"本期用量 {reading.period_value:.1f}{reading.unit} "
                f"倍率 {reading.multiplier:g} 状态 {reading.status}"
            )
        self.source_row_detail.setVisible(True)
