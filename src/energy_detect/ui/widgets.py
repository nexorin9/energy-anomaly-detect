"""桌面端通用组件骨架：状态徽标、空态 / 错态 / 加载态、Toast、卡片容器。

为什么单独一层
--------------
本轮的主屏是**灰度骨架**：先搭容器与状态样式，再由后续任务把真实判定数据
接进来（队列表格 id 13、详情面板 id 43、派单面板 id 44）。为了让这三处
容器长得一样、状态语义一样，通用组件先落在这里。

三条纪律
--------
1. **颜色一律走令牌**：组件里不出现任何裸色值，取色统一走
   ``theme.to_qcolor(theme, "color.xxx")``；字号、间距、圆角同理。
2. **空态必须给下一步动作**：只写「暂无数据」的空态不合格，空态卡要给
   「去设置页检查数据源」这类可点的下一步。
3. **不靠颜色单独表意**：徽标同时带文字，色觉障碍用户也能读懂状态。
"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QPainter, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from . import icons
from .theme import Theme, default_theme, font_families, to_qcolor

__all__ = [
    "EmptyState",
    "ErrorState",
    "LoadingState",
    "PanelCard",
    "StateCard",
    "StatusBadge",
    "Toast",
    "UIPreview",
]


class StatusBadge(QLabel):
    """状态徽标：底色 + 文字，颜色取自语义四色。

    ``kind`` 取 ``success`` / ``warning`` / ``danger`` / ``info`` / ``neutral``，
    映射到 ``theme.qss`` 里已有的 ``QLabel[role="badge…"]`` 规则。
    """

    ROLES = {
        "success": "badgeSuccess",
        "warning": "badgeWarning",
        "danger": "badgeDanger",
        "info": "badgeInfo",
        "neutral": "badgeNeutral",
    }

    def __init__(self, text: str = "", kind: str = "neutral", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # 固定纵向尺寸：徽标是行内元素，不该被所在行的布局拉高。
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.setProperty("role", self.ROLES.get(kind, self.ROLES["neutral"]))
        self.set_kind(kind)

    def set_kind(self, kind: str) -> None:
        """切换语义档（徽标颜色随之改变，文字不变）。"""
        role = self.ROLES.get(kind, self.ROLES["neutral"])
        if self.property("role") != role:
            self.setProperty("role", role)
            self.style().unpolish(self)
            self.style().polish(self)

    def set_text(self, text: str) -> None:
        self.setText(text)


class StateCard(QWidget):
    """状态卡骨架：图标 + 标题 + 说明 + 动作位。

    三个派生类（空态 / 错态 / 加载态）共用这套结构，只改语义角色与文案。
    """

    def __init__(
        self,
        title: str,
        description: str = "",
        icon_name: str = "info",
        theme: Optional[Theme] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self.setObjectName("stateCard")
        self.setProperty("state", "empty")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)

        self.icon_label = QLabel(self)
        self.icon_label.setObjectName("stateIcon")
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setFixedSize(40, 40)
        self.icon_label.setPixmap(
            icons.icon_pixmap(icon_name, to_qcolor(self._theme, "color.text-placeholder"), 24)
        )
        layout.addWidget(self.icon_label, 0, Qt.AlignmentFlag.AlignHCenter)

        self.title_label = QLabel(title, self)
        self.title_label.setProperty("role", "stateTitle")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)

        self.description_label = QLabel(description, self)
        self.description_label.setProperty("role", "stateDescription")
        self.description_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.description_label.setWordWrap(True)
        layout.addWidget(self.description_label)

        self.action_layout = QHBoxLayout()
        self.action_layout.setContentsMargins(0, 4, 0, 0)
        self.action_layout.setSpacing(8)
        layout.addLayout(self.action_layout)
        layout.addStretch(1)

    def set_description(self, text: str) -> None:
        self.description_label.setText(text)

    def add_action(self, button: QPushButton) -> None:
        """给状态卡加一个动作按钮（空态的下一步入口）。"""
        self.action_layout.addWidget(button, 0, Qt.AlignmentFlag.AlignHCenter)

    def set_state(self, state: str) -> None:
        """切换语义状态（``empty`` / ``error`` / ``loading``）。"""
        self.setProperty("state", state)
        self.style().unpolish(self)
        self.style().polish(self)


class EmptyState(StateCard):
    """空态：必须给出下一步动作，不能只写「暂无数据」。"""

    def __init__(
        self,
        title: str = "本轮没有待核查项",
        description: str = "去设置页检查数据源，或把本期抄表投进投递目录后重新跑批。",
        theme: Optional[Theme] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(title, description, icon_name="inbox", theme=theme, parent=parent)
        self.set_state("empty")

        self.action_button = QPushButton("去设置页检查数据源", self)
        self.action_button.setProperty("role", "ghost")
        self.add_action(self.action_button)


class ErrorState(StateCard):
    """错态：说明 + 重试入口，不吞掉错误。"""

    def __init__(
        self,
        title: str = "取数失败",
        description: str = "能源平台返回异常，本轮结果未落库。",
        theme: Optional[Theme] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(title, description, icon_name="error", theme=theme, parent=parent)
        self.set_state("error")

        self.action_button = QPushButton("重试", self)
        self.add_action(self.action_button)


class LoadingState(QWidget):
    """加载态：不确定进度条 + 一句说明。

    用 ``QProgressBar`` 的忙碌模式表示「在跑」，不在界面代码里另加动画，
    以守住「动效只留三处」的纪律。
    """

    def __init__(
        self,
        description: str = "正在跑批，请稍候…",
        theme: Optional[Theme] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self.setObjectName("stateCard")
        self.setProperty("state", "loading")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(8)

        self.progress = QProgressBar(self)
        self.progress.setRange(0, 0)  # 忙碌模式
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        layout.addWidget(self.progress)

        self.description_label = QLabel(description, self)
        self.description_label.setProperty("role", "stateDescription")
        self.description_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.description_label.setWordWrap(True)
        layout.addWidget(self.description_label)
        layout.addStretch(1)


class Toast(QFrame):
    """轻提示：写操作完成后的即时反馈。

    不做淡入淡出动画（动效配额留给按钮按下 / 面板进出 / 视图切换），
    到点自动消失，也允许调用方手动关闭。
    """

    KINDS = {"success": "semantic.success", "warning": "semantic.warning",
             "danger": "semantic.danger", "info": "semantic.info"}

    def __init__(
        self,
        message: str,
        kind: str = "info",
        theme: Optional[Theme] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self.setObjectName("toast")
        self.setProperty("kind", kind if kind in self.KINDS else "info")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(8)

        self.message_label = QLabel(message, self)
        self.message_label.setProperty("role", "toastText")
        self.message_label.setWordWrap(True)
        layout.addWidget(self.message_label, 1)

        self.close_button = QPushButton("知道了", self)
        self.close_button.setProperty("role", "ghost")
        self.close_button.clicked.connect(self.close_toast)
        layout.addWidget(self.close_button, 0)

    def close_toast(self) -> None:
        self.close()
        self.deleteLater()

    @staticmethod
    def show_toast(
        parent: QWidget,
        message: str,
        kind: str = "info",
        timeout_ms: int = 4000,
        theme: Optional[Theme] = None,
    ) -> "Toast":
        """在父窗口右下角弹一条提示，自动消失。"""
        toast = Toast(message, kind=kind, theme=theme, parent=parent)
        toast.adjustSize()
        parent.layout()  # 触发一次布局刷新，拿到父窗口尺寸
        toast.move(
            max(parent.width() - toast.width() - 24, 0),
            max(parent.height() - toast.height() - 24, 0),
        )
        toast.show()
        timer = QTimer(toast)
        timer.setSingleShot(True)
        timer.timeout.connect(toast.close_toast)
        timer.start(max(timeout_ms, 0))
        return toast


class PanelCard(QFrame):
    """列容器卡片：标题行（标题 + 副标题 + 计数徽标）+ 内容区。

    三栏主屏的每一栏都是这张卡片，保证三栏的标题位置、留白、圆角完全一致。
    """

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        theme: Optional[Theme] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self.setObjectName("columnSurface")
        self.setProperty("role", "panel")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        header = QWidget(self)
        header.setObjectName("panelHeader")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(16, 12, 16, 12)
        header_layout.setSpacing(8)

        titles = QVBoxLayout()
        titles.setContentsMargins(0, 0, 0, 0)
        titles.setSpacing(2)

        self.title_label = QLabel(title, header)
        self.title_label.setProperty("role", "panelTitle")
        titles.addWidget(self.title_label)

        self.subtitle_label = QLabel(subtitle, header)
        self.subtitle_label.setProperty("role", "panelSubtitle")
        self.subtitle_label.setVisible(bool(subtitle))
        titles.addWidget(self.subtitle_label)

        header_layout.addLayout(titles, 1)

        self.count_badge = StatusBadge("", "neutral", header)
        self.count_badge.setVisible(False)
        header_layout.addWidget(self.count_badge, 0, Qt.AlignmentFlag.AlignTop)

        outer.addWidget(header)

        self.body_layout = QVBoxLayout()
        self.body_layout.setContentsMargins(16, 0, 16, 16)
        self.body_layout.setSpacing(12)
        outer.addLayout(self.body_layout, 1)

    def set_count(self, count: int, kind: str = "neutral") -> None:
        """设置标题右侧的计数徽标。

        0 条走中性色：橙色徽标意味着「有待确认的」，空列挂橙色会误导。
        """
        self.count_badge.set_text(str(count))
        self.count_badge.set_kind(kind if count > 0 else "neutral")
        self.count_badge.setVisible(True)

    def body(self) -> QVBoxLayout:
        """内容区布局，调用方往里放组件。"""
        return self.body_layout


class UIPreview(QWidget):
    """八态预览器：把同一套组件的八种状态并排摆出来。

    状态清单：默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空 / 错。
    悬停、按下、焦点三种状态在静态预览里用令牌值直接复刻（伪状态无法在
    离屏环境里触发），因此预览与真实渲染的配色来自同一批令牌，不会走样。

    用途：设计走查、离屏截图、以及测试断言「八态都能构造出来」。
    """

    STATES = ("default", "hover", "pressed", "focus", "disabled", "loading", "empty", "error")

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self.setObjectName("previewSurface")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        title = QLabel("组件状态预览（八态）", self)
        title.setProperty("role", "panelTitle")
        layout.addWidget(title)

        self.button = QPushButton("确认并派单", self)
        self.button.setProperty("role", "primary")
        layout.addWidget(self.button)

        self.empty_state = EmptyState(theme=self._theme, parent=self)
        self.error_state = ErrorState(theme=self._theme, parent=self)
        self.loading_state = LoadingState(theme=self._theme, parent=self)

        self._stack_host = QWidget(self)
        self._stack_layout = QVBoxLayout(self._stack_host)
        self._stack_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._stack_host)

        self.set_state("default")

    def set_state(self, state: str) -> None:
        """切到某个状态并重绘预览区。"""
        if state not in self.STATES:
            raise ValueError(f"未知状态：{state}（可用：{'、'.join(self.STATES)}）")
        self._state = state
        self._stack_layout.removeWidget(self.empty_state)
        self._stack_layout.removeWidget(self.error_state)
        self._stack_layout.removeWidget(self.loading_state)
        self.empty_state.hide()
        self.error_state.hide()
        self.loading_state.hide()

        if state == "loading":
            self.loading_state.show()
            self._stack_layout.addWidget(self.loading_state)
        elif state == "empty":
            self.empty_state.show()
            self._stack_layout.addWidget(self.empty_state)
        elif state == "error":
            self.error_state.show()
            self._stack_layout.addWidget(self.error_state)
        else:
            self._apply_button_state(state)

    def _apply_button_state(self, state: str) -> None:
        """用令牌值复刻按钮的悬停 / 按下 / 焦点 / 禁用观感。"""
        theme = self._theme
        self.button.setEnabled(state != "disabled")
        self.button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        rules: list[str] = []
        if state == "hover":
            rules.append(f"background-color: {to_qcolor(theme, 'color.primary-strong-hover').name()};")
            rules.append(f"border-color: {to_qcolor(theme, 'color.primary-strong-hover').name()};")
        elif state == "pressed":
            rules.append(f"background-color: {to_qcolor(theme, 'color.primary-pressed').name()};")
            rules.append(f"border-color: {to_qcolor(theme, 'color.primary-pressed').name()};")
        elif state == "focus":
            rules.append(f"border: 2px solid {to_qcolor(theme, 'focus.ring-color').name()};")
        self.button.setStyleSheet(" ".join(rules))
        if state == "focus":
            self.button.setFocus(Qt.FocusReason.OtherFocusReason)

    @property
    def state(self) -> str:
        return self._state


def numeric_font(theme: Theme) -> QFont:
    """数值列用的等宽字体（``font.mono`` 令牌）。"""
    font = QFont()
    font.setFamilies(font_families(theme, "font.mono"))
    font.setPointSize(9)
    return font


def paint_skeleton_bar(
    painter: QPainter,
    rect,
    color,
    radius: int = 3,
    width_ratio: float = 1.0,
) -> None:
    """画一条灰度骨架条（骨架屏占位，不是数据）。"""
    from PySide6.QtCore import QRectF

    target = QRectF(rect)
    target.setWidth(target.width() * width_ratio)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(color)
    painter.drawRoundedRect(target, radius, radius)


def skeleton_pixmap(theme: Theme, name: str, size: int) -> QPixmap:
    """按令牌色渲染图标（骨架屏里的占位图标）。"""
    return icons.icon_pixmap(name, to_qcolor(theme, "color.text-placeholder"), size)
