"""托盘常驻 + 气泡提示 + 角标 + 右键菜单（Task 45）。

形态族「批处理守护」的桌面入口之一：程序收进托盘常驻，按调度跑批；
批次结束后气泡提示**「本轮 N 条待确认」**（从台账
:meth:`~energy_detect.ledger.Ledger.query_pending_review` 计数），主屏窗口
任务栏图标带数字角标，右键菜单三项动作接真实行为：

- **立即跑批** → :meth:`~energy_detect.scheduler.BatchScheduler.trigger_now`
  （后台 worker 线程，与桌面入口同跑 :func:`~energy_detect.scheduler.run_kernel_batch`）；
- **打开主屏** → :meth:`~energy_detect.ui.main_window.MainWindow.show` 并前置；
- **退出** → 停调度器 + ``QApplication.quit()``。

图标纪律：一律走 :mod:`energy_detect.ui.icons` 的静态 SVG 子集（Material
Symbols 绘制语言，24 网格 2px 笔画），**禁 emoji 当图标**；颜色全部取
``design-system/tokens.json`` 令牌（``color.primary`` / ``semantic.danger``
/ ``semantic.on-danger``），源码不出现裸色值。

离屏测试口径：``QT_QPA_PLATFORM=offscreen`` 下 :class:`QSystemTrayIcon`
可构造但可能不真实显示——测试用信号（``batch_notified`` / ``batch_failed``）
与属性（``pending_count`` / ``badge_count`` / ``last_bubble_body``）断言，
不依赖真实托盘渲染。
"""

from __future__ import annotations

from typing import Any, Optional

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QFont, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from ..scheduler import BatchRunResult
from . import icons
from .theme import Theme, default_theme, font_families, to_qcolor

__all__ = ["BUBBLE_TITLE", "TrayIcon"]

#: 气泡标题（院内口语：不堆技术词）
BUBBLE_TITLE = "分项用能异常检测"

#: 托盘基图标（Material Symbols 静态子集里的 schedule——常驻调度语义）
TRAY_ICON_NAME = "schedule"

#: 托盘图标逻辑尺寸（px）；角标数字字号由它派生，不写死第二个尺寸字面量
TRAY_ICON_SIZE = 22


class TrayIcon(QSystemTrayIcon):
    """托盘常驻图标：气泡 + 角标 + 右键菜单（立即跑批 / 打开主屏 / 退出）。

    参数
    ----
    scheduler:
        :class:`~energy_detect.scheduler.BatchScheduler`；「立即跑批」动作接
        ``trigger_now(wait=False)``。缺省时该动作给出明确气泡提示而不是静默。
    window:
        主窗口实例或返回主窗口的工厂（懒创建）；「打开主屏」动作接
        ``show() + raise_() + activateWindow()``，角标同时画到窗口图标上。
    ledger:
        待确认计数来源；缺省取 ``scheduler.ledger``。
    """

    #: 跑批结束后发出：本轮待确认条数（离屏测试断言用）
    batch_notified = Signal(int)
    #: 跑批失败时发出：失败原因（不把失败当无事发生）
    batch_failed = Signal(str)

    def __init__(
        self,
        *,
        scheduler: Any = None,
        window: Any = None,
        ledger: Any = None,
        theme: Optional[Theme] = None,
        parent: Any = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self.scheduler = scheduler
        self._window = window
        self.ledger = ledger if ledger is not None else getattr(scheduler, "ledger", None)
        #: 本轮待确认条数（``refresh_pending`` / ``notify_batch_finished`` 更新）
        self.pending_count = 0
        #: 角标数字（0 = 不画角标）
        self.badge_count = 0
        self.last_bubble_title = ""
        self.last_bubble_body = ""

        self._apply_base_icon()
        self._build_menu()
        self.setToolTip("分项用能异常检测系统 · 托盘常驻")

    # ------------------------------------------------------------ 图标与菜单

    def _apply_base_icon(self) -> None:
        self.setIcon(
            QIcon(
                icons.icon_pixmap(
                    TRAY_ICON_NAME, to_qcolor(self._theme, "color.primary"), TRAY_ICON_SIZE
                )
            )
        )

    def _icon_action(self, menu: QMenu, icon_name: str, text: str):
        action = menu.addAction(
            QIcon(
                icons.icon_pixmap(
                    icon_name, to_qcolor(self._theme, "color.text"), 16
                )
            ),
            text,
        )
        return action

    def _build_menu(self) -> None:
        menu = QMenu()
        menu.setObjectName("trayMenu")
        self.action_run_batch = self._icon_action(menu, "refresh", "立即跑批")
        self.action_open_main = self._icon_action(menu, "arrow_forward", "打开主屏")
        menu.addSeparator()
        self.action_quit = self._icon_action(menu, "close", "退出")
        self.action_run_batch.triggered.connect(self._on_run_batch)
        self.action_open_main.triggered.connect(self._on_open_main)
        self.action_quit.triggered.connect(self._on_quit)
        self.setContextMenu(menu)
        self.tray_menu = menu

    def set_window(self, window: Any) -> None:
        """装配主窗口（实例或工厂）；已有角标时立即重画窗口图标。"""
        self._window = window
        if self.badge_count > 0:
            self.apply_badge(self.badge_count)

    def _resolve_window(self) -> Any:
        window = self._window
        if window is not None and callable(window):
            window = window()
        return window

    # ------------------------------------------------------------ 菜单动作

    def _on_run_batch(self) -> None:
        if self.scheduler is None:
            self._show_bubble(BUBBLE_TITLE, "未配置调度器，无法跑批")
            return
        # 后台 worker 跑批：与桌面入口同跑 run_kernel_batch，同批结果一致
        self.scheduler.trigger_now(wait=False, trigger="manual")
        self._show_bubble(BUBBLE_TITLE, "已触发后台跑批，完成后提示本轮待确认条数")

    def _on_open_main(self) -> None:
        window = self._resolve_window()
        if window is None:
            self._show_bubble(BUBBLE_TITLE, "未配置主屏窗口")
            return
        window.show()
        window.raise_()
        window.activateWindow()

    def _on_quit(self) -> None:
        if self.scheduler is not None:
            self.scheduler.stop()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    # ------------------------------------------------------------ 气泡与角标

    def _show_bubble(self, title: str, body: str) -> None:
        """气泡提示：先记属性（离屏可断言），再尽力调系统气泡。"""
        self.last_bubble_title = title
        self.last_bubble_body = body
        try:
            self.showMessage(title, body, QSystemTrayIcon.MessageIcon.NoIcon, 5000)
        except Exception:  # noqa: BLE001——offscreen 平台可能不支持真实气泡
            pass

    def refresh_pending(self, period: Optional[str] = None) -> int:
        """从台账数待核查条数 → 更新气泡「本轮 N 条待确认」与角标；返回条数。

        ``period`` 非空时只数该期间（「本轮」口径）；为空数全部待确认。
        """
        if self.ledger is None:
            self.batch_failed.emit("未配置台账，无法统计待确认条数")
            return 0
        count = len(self.ledger.query_pending_review(period))
        self.pending_count = count
        self._show_bubble(BUBBLE_TITLE, f"本轮 {count} 条待确认")
        self.apply_badge(count)
        self.batch_notified.emit(count)
        return count

    def notify_batch_finished(self, result: Optional[BatchRunResult] = None) -> int:
        """跑批结束（成功或失败）后的托盘提示入口。

        成功 → 按本批期间数待确认，气泡「本轮 N 条待确认」+ 角标；
        失败（``scheduler.last_error`` 非空）→ 气泡提示失败原因并发
        ``batch_failed`` 信号，**不把失败当无事发生**。
        """
        error = (
            getattr(self.scheduler, "last_error", "")
            if self.scheduler is not None
            else ""
        )
        if error:
            self.batch_failed.emit(error)
            self._show_bubble(BUBBLE_TITLE, f"本批跑批失败：{error}")
            return self.pending_count
        period = result.period if result is not None else None
        return self.refresh_pending(period=period or None)

    def _badge_pixmap(self, count: int) -> QPixmap:
        """基图标 + 右上危险色数字角标（窗口任务栏图标角标的真实绘制）。"""
        base = icons.icon_pixmap(
            TRAY_ICON_NAME, to_qcolor(self._theme, "color.primary"), TRAY_ICON_SIZE
        )
        if count <= 0:
            return base
        dpr = base.devicePixelRatio() or 1
        canvas = QPixmap(base.size())
        canvas.setDevicePixelRatio(dpr)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.drawPixmap(0, 0, base)

        text = str(count) if count <= 99 else "99+"
        family = font_families(self._theme, "font.sans")
        font = QFont(family[0] if family else "")
        # 角标数字字号随图标尺寸派生（约 45%），不另立裸尺寸
        font.setPixelSize(max(7, int(TRAY_ICON_SIZE * 0.45)))
        font.setBold(True)
        painter.setFont(font)
        text_width = painter.fontMetrics().horizontalAdvance(text)
        diameter = max(text_width + 6, int(TRAY_ICON_SIZE * 0.5))
        rect = QRectF(TRAY_ICON_SIZE - diameter + 1, -1, diameter, diameter)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(to_qcolor(self._theme, "semantic.danger")))
        painter.drawEllipse(rect)
        painter.setPen(QPen(to_qcolor(self._theme, "semantic.on-danger")))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        painter.end()
        return canvas

    def apply_badge(self, count: int) -> None:
        """更新角标：托盘图标 + 主屏窗口图标（任务栏数字）+ 属性（离屏断言）。"""
        self.badge_count = max(0, int(count))
        icon = QIcon(self._badge_pixmap(self.badge_count))
        self.setIcon(icon)
        window = self._resolve_window()
        if window is not None:
            window.setWindowIcon(icon)
            window.setProperty("taskbarBadgeCount", self.badge_count)

    # ------------------------------------------------------------ 自检辅助

    def menu_actions(self) -> dict[str, Any]:
        """右键菜单动作表（名称 → QAction），供测试与装配自检。"""
        return {
            "立即跑批": self.action_run_batch,
            "打开主屏": self.action_open_main,
            "退出": self.action_quit,
        }