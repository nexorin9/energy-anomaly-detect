"""主窗口：三栏工作台的灰度骨架。

版面
----
```
┌──────────────────────────────────────────────────────────────────┐
│ 分项用能异常检测系统          期间 2026-10      [骨架预览]        │  页头
│ [机器初判 · 待人工复核]                                          │  提示条
├───────────────┬──────────────────────────┬───────────────────────┤
│ 本班异常      │ 已派单                    │ 已核查                │
│ 异常队列      │ 详情与证据行              │ 回执历史              │
│ （7 列）      │ 派单动作（表单 + 闸门）    │ 待发队列              │
└───────────────┴──────────────────────────┴───────────────────────┘
```

三栏与业务状态的对应
--------------------
* **左 · 本班异常**：待核查队列（机器初判的候选，按异常度排序）。
* **中 · 已派单**：所选异常的详情与证据行，以及**派单动作**（核查单表单 +
  人工复核闸门 + 确认并派单）。这是「从待核查走到已派单」的那一段。
* **右 · 已核查**：回执历史（已派单工单的状态与核查人）与待发队列
  （重试耗尽、需人工重发的条目）。

一屏一个主角
------------
全屏只有「确认并派单」是 ``role="primary"``（且默认禁用，须先勾选人工复核）；
其余按钮一律次级描边或幽灵按钮。:meth:`MainWindow.primary_buttons` 供自检
断言「同屏不出现两个同权重主按钮」。

业务接线（id 44）
-----------------
三栏结构不变；派单面板经 :meth:`MainWindow.attach_business` 接入真实业务：
台账（SQLite）、人工确认闸门（closure.confirm）、ITSM 幂等写回客户端
（closure.itsm_client，凭据一律环境变量）。接线后：队列选中 → 核查单带出；
派单成功 → 右栏回执历史刷新（``ledger.query_receipts``）；外发失败/重发 →
待发队列刷新（``client.list_pending`` / ``resend_pending``）。未接线时窗口
保持骨架可开（不读台账、不发请求）。
"""

from __future__ import annotations

import sys
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from .detail_panel import DetailPanel
from .dispatch_panel import (
    DispatchPanel,
    PendingQueueView,
    ReceiptHistoryTable,
    receipt_rows_from,
)
from .queue_table import QueuePanel
from .theme import Theme, apply_theme, default_theme
from .widgets import PanelCard, StatusBadge

__all__ = ["MainWindow", "main"]


class MainWindow(QMainWindow):
    """主窗口（三栏灰度骨架）。"""

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self.setWindowTitle("分项用能异常检测系统")
        self.resize(1440, 900)

        # 业务依赖（attach_business 注入；缺省 None = 骨架模式，不发任何请求）
        self._ledger = None
        self._itsm_client = None
        self._ticket_provider = None

        root = QWidget(self)
        root.setObjectName("appRoot")
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(16, 16, 16, 12)
        root_layout.setSpacing(12)

        root_layout.addWidget(self._build_header())

        splitter = QSplitter(Qt.Orientation.Horizontal, root)
        splitter.setObjectName("mainSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(6)

        self.pending_card = self._build_pending_column()
        self.dispatched_card = self._build_dispatched_column()
        self.checked_card = self._build_checked_column()

        splitter.addWidget(self.pending_card)
        splitter.addWidget(self.dispatched_card)
        splitter.addWidget(self.checked_card)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 4)
        splitter.setStretchFactor(2, 3)
        splitter.setSizes([470, 540, 380])

        root_layout.addWidget(splitter, 1)
        self.setCentralWidget(root)

        self.status = QStatusBar(self)
        self.setStatusBar(self.status)
        self.status.showMessage("上次跑批：尚未跑批 · 待确认 0 条")

    # ------------------------------------------------------------------ 页头
    def _build_header(self) -> QWidget:
        header = QWidget(self)
        header.setObjectName("pageHeader")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)

        titles = QVBoxLayout()
        titles.setContentsMargins(0, 0, 0, 0)
        titles.setSpacing(4)

        title = QLabel("分项用能异常检测系统", header)
        title.setProperty("role", "pageTitle")
        titles.addWidget(title)

        notice = QLabel("机器初判 · 待人工复核 —— 派单前请逐条人工复核", header)
        notice.setProperty("role", "notice")
        titles.addWidget(notice)

        layout.addLayout(titles, 1)

        self.period_label = QLabel("期间 2026-10", header)
        self.period_label.setProperty("role", "panelSubtitle")
        layout.addWidget(self.period_label, 0)

        self.stage_badge = StatusBadge("骨架预览", "info", header)
        layout.addWidget(self.stage_badge, 0)

        return header

    # ------------------------------------------------------------------ 三栏
    def _build_pending_column(self) -> PanelCard:
        card = PanelCard("本班异常", "待核查队列 · 按异常度排序", theme=self._theme, parent=self)
        card.set_count(0, "warning")
        self.queue_panel = QueuePanel(theme=self._theme, parent=card)
        card.body().addWidget(self.queue_panel, 1)
        return card

    def _build_dispatched_column(self) -> PanelCard:
        card = PanelCard("已派单", "所选异常详情 · 证据行 · 派单动作", theme=self._theme, parent=self)
        card.set_count(0, "neutral")

        split = QSplitter(Qt.Orientation.Vertical, card)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(6)

        self.detail_panel = DetailPanel(theme=self._theme, parent=split)
        # 详情区至少要放得下「折线 + 方向 + 贡献条 + 证据行表」四块，
        # 否则证据行表会被挤出可视区（骨架阶段就该让人看见整张版式）。
        self.detail_panel.setMinimumHeight(392)
        self.dispatch_actions = DispatchPanel(theme=self._theme, parent=split)

        split.addWidget(self.detail_panel)
        split.addWidget(self.dispatch_actions)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)
        split.setSizes([500, 250])

        card.body().addWidget(split, 1)
        return card

    def _build_checked_column(self) -> PanelCard:
        card = PanelCard("已核查", "回执历史 · 待发队列", theme=self._theme, parent=self)
        card.set_count(0, "success")

        receipt_title = QLabel("回执历史", card)
        receipt_title.setProperty("role", "panelSubtitle")
        card.body().addWidget(receipt_title)

        self.receipt_table = ReceiptHistoryTable(theme=self._theme, parent=card)
        card.body().addWidget(self.receipt_table, 1)

        pending_title = QLabel("待发队列", card)
        pending_title.setProperty("role", "panelSubtitle")
        card.body().addWidget(pending_title)

        self.pending_queue = PendingQueueView(theme=self._theme, parent=card)
        card.body().addWidget(self.pending_queue, 0)

        return card

    # ------------------------------------------------------------------ 业务接线（id 44）
    def attach_business(
        self,
        *,
        ledger=None,
        gate=None,
        client=None,
        ticket_provider=None,
    ) -> None:
        """把派单面板接到真实业务：台账 / 确认闸门 / ITSM 客户端 / 核查单提供者。

        ``ticket_provider(meter_id, period) -> Ticket | None``：队列选中行时
        由外部提供核查单（台账无 ticket 查询接口，接线方注入；id 45 跑批
        管道接管后由批处理侧供给）。
        """
        self._ledger = ledger
        self._itsm_client = client
        self._ticket_provider = ticket_provider
        self.dispatch_actions.attach_business(ledger=ledger, gate=gate, client=client)

        self.dispatch_actions.dispatched.connect(self._on_dispatched)
        self.dispatch_actions.outbound_failed.connect(lambda _msg: self.refresh_pending())
        self.dispatch_actions.rejected.connect(lambda _payload: self.refresh_pending())
        self.dispatch_actions.withdrawn.connect(self._on_ticket_loaded_current)
        self.dispatch_actions.ticket_loaded.connect(self._on_ticket_loaded)
        self.pending_queue.resend_requested.connect(self._on_resend_pending)

        selection = self.queue_panel.table.selectionModel()
        if selection is not None:
            selection.selectionChanged.connect(self._on_queue_selection_changed)

        self.refresh_pending()

    def _on_ticket_loaded(self, meter_id: str, period: str) -> None:
        """核查单带出 / 状态变化 → 右栏回执历史按 (meter_id, period) 刷新。"""
        if self._ledger is None:
            return
        self.receipt_table.set_rows(receipt_rows_from(self._ledger, meter_id, period))

    def _on_ticket_loaded_current(self, payload) -> None:
        if isinstance(payload, dict) and payload.get("meter_id"):
            self._on_ticket_loaded(str(payload["meter_id"]), str(payload.get("period", "")))

    def _on_dispatched(self, receipt) -> None:
        """派单成功：刷新回执历史（回执号回填）与待发队列。"""
        self._on_ticket_loaded(receipt.meter_id, receipt.period)
        self.refresh_pending()
        self.status.showMessage(f"派单成功：工单 {receipt.work_order_no}", 8000)

    def _on_queue_selection_changed(self, selected, _deselected) -> None:
        """队列选中行 → 详情面板带出 + 核查单带出进派单面板。"""
        if self._ledger is None or not selected.indexes():
            return
        model = self.queue_panel.table.model
        row = model.row_at(selected.indexes()[0].row())
        meter_id = str(row.get("meter_id", "") or "")
        period = str(row.get("period", "") or "")
        if not meter_id or not period:
            return
        # 详情面板：基线 vs 实测折线 + z 分条 + 证据行（消费台账，不重新判定）
        self._populate_detail(meter_id, period)
        # 派单表单：核查单字段（ticket_provider 注入）
        if self._ticket_provider is not None:
            ticket = self._ticket_provider(meter_id, period)
            if ticket is not None:
                self.dispatch_actions.set_ticket(ticket)

    def _populate_detail(self, meter_id: str, period: str) -> None:
        """选中行 → 详情面板接真实判定数据（折线/方向/贡献条/证据行/往次结论）。"""
        verdict = self._ledger.query_verdict(meter_id, period)
        if verdict is None:
            return
        # 折线需要该表计全量历史（query_readings 不带 period 过滤 → 全期间）
        readings = self._ledger.query_readings(meter_id=meter_id)
        fault_hint = ""
        if verdict.outcome == "known_fault":
            fault_hint = verdict.abstain_reason or "坏表挂账（R10 不进待核查队列）"
        self.detail_panel.set_assessment(
            verdict,
            readings=readings,
            past_conclusion=verdict.past_conclusion or "",
            fault_hint=fault_hint,
        )

    def refresh_pending(self) -> None:
        """待发队列可见：client.list_pending() 的重试耗尽条目（不静默丢弃）。"""
        if self._itsm_client is None:
            return
        try:
            entries = self._itsm_client.list_pending()
        except Exception as exc:  # noqa: BLE001 - 读取失败显式报错，不吞错
            self.status.showMessage(f"待发队列读取失败：{exc}")
            return
        self.pending_queue.set_pending_entries(entries)
        self.checked_card.set_count(len(entries), "warning")

    def refresh_queue(self, period: Optional[str] = None) -> int:
        """跑批结束后刷新左栏待核查队列（从台账消费，不重新判定）。

        ``ledger.query_pending_review(period)`` → ``verdict_rows_from`` →
        队列表格；同步左栏计数与状态栏「上次跑批：… 待确认 N 条」。
        返回待确认条数。托盘气泡（``TrayIcon.batch_notified``）与桌面入口
        跑批完成后都调本方法——这是「批处理守护」形态把后台结果送上主屏的
        唯一通路。
        """
        if self._ledger is None:
            return 0
        from .queue_table import verdict_rows_from

        try:
            verdicts = self._ledger.query_pending_review(period)
        except Exception as exc:  # noqa: BLE001 - 读取失败显式报错，不吞错
            self.status.showMessage(f"待核查队列读取失败：{exc}")
            return 0
        rows = verdict_rows_from(verdicts)
        self.queue_panel.set_rows(rows)
        self.pending_card.set_count(len(rows), "warning")
        self.status.showMessage(
            f"待确认 {len(rows)} 条" + (f"（期间 {period}）" if period else ""), 8000
        )
        return len(rows)

    def _on_resend_pending(self, pending_id: int) -> None:
        """手动重发：调 resend_pending(pending_id)；失败保留条目并显式报错。"""
        if self._itsm_client is None:
            self.status.showMessage("未接入 ITSM 客户端，无法重发")
            return
        try:
            result = self._itsm_client.resend_pending(pending_id)
        except Exception as exc:  # noqa: BLE001 - ItsmError 等显式报错，条目不丢
            self.status.showMessage(f"重发失败（条目保留在待发队列）：{exc}")
            return
        self.refresh_pending()
        if self._ledger is not None:
            self.receipt_table.set_rows(
                receipt_rows_from(
                    self._ledger, result.receipt.meter_id, result.receipt.period
                )
            )
        self.status.showMessage(
            f"重发成功：工单 {result.receipt.work_order_no}", 8000
        )

    # ------------------------------------------------------------------ 自检辅助
    def primary_buttons(self) -> list:
        """返回主屏上所有 ``role="primary"`` 的按钮（自检用：必须只有一个）。"""
        found = []
        for button in self.findChildren(type(self.dispatch_actions.dispatch_button)):
            if button.property("role") == "primary":
                found.append(button)
        return found


def main(argv: Optional[list[str]] = None) -> int:
    """启动桌面程序：三栏主屏 + 派单面板接真实业务 + 托盘常驻跑批调度。

    「批处理守护」形态：托盘常驻，按调度（月结日 + 手动）触发跑批 → 后台
    worker → 产出待核查队列 → 托盘气泡「本轮 N 条待确认」+ 主屏队列刷新。
    凭据一律环境变量（ITSM_TOKEN / ITSM_BASE_URL）；单写者锁防并发写坏台账。
    """
    app = QApplication.instance() or QApplication(sys.argv if argv is None else argv)
    apply_theme(app, default_theme())
    window = MainWindow()
    _attach_default_business(window)
    _wire_tray_and_scheduler(window)
    window.refresh_queue()  # 启动即加载既有待确认队列（从台账消费，不重新判定）
    window.show()
    return app.exec()


def _attach_default_business(window: MainWindow) -> None:
    """桌面入口默认接线：SQLite 台账 + 人工确认闸门 + ITSM 幂等写回客户端。

    接入失败（台账不可写 / 配置缺失）不阻塞开窗：状态栏显式报错，派单面板
    保持零外发——宁可不派单，不可静默。
    """
    try:
        from ..closure.confirm import ConfirmationGate
        from ..closure.itsm_client import ItsMClient
        from ..ledger import Ledger, default_db_path

        ledger = Ledger(default_db_path())
        ledger.migrate()
        gate = ConfirmationGate(ledger)
        client = ItsMClient(ledger, gate=gate)
        window.attach_business(ledger=ledger, gate=gate, client=client)
    except Exception as exc:  # noqa: BLE001 - 开窗优先，错误显式进状态栏
        window.status.showMessage(f"派单通道未接入：{exc}")


def _wire_tray_and_scheduler(window: MainWindow) -> None:
    """托盘常驻 + 后台批处理调度（「批处理守护」形态的装配）。

    - **单写者锁**：同一台机器只允许一个写者进程，第二实例明确提示并不常驻
      （避免并发写坏台账）；
    - **跑批→主屏**：批次结束托盘气泡「本轮 N 条待确认」+ 主屏队列刷新
      （:meth:`MainWindow.refresh_queue` 是后台结果送上主屏的唯一通路）；
    - 接线失败不阻塞开窗（保证「双击能看见界面」），错误显式进状态栏。
    """
    if window._ledger is None:
        return  # 台账未接入（派单通道已报错），托盘/调度无从谈起
    try:
        from ..config import load_app_config, user_data_dir
        from ..observability import StructuredLogger
        from ..scheduler import BatchScheduler, SingleWriterLock, WriterLockBusy
        from .tray import TrayIcon

        cfg = load_app_config()
        data_dir = user_data_dir()

        # 单写者锁：已有实例在跑则本实例明确提示、不常驻
        lock = SingleWriterLock(data_dir / ".writer.lock")
        try:
            lock.acquire()
        except WriterLockBusy as exc:
            window.status.showMessage(str(exc), 15000)
            return

        inbox = data_dir / cfg.paths.inbox_dir
        logger = StructuredLogger(data_dir / cfg.paths.logs_dir / "energy_detect.log.jsonl")
        scheduler = BatchScheduler(
            ledger=window._ledger,
            source=inbox,
            config=cfg,
            logger=logger,
            threshold=cfg.thresholds.deviation_ratio,
            min_periods=cfg.thresholds.min_history_periods,
        )
        tray = TrayIcon(
            scheduler=scheduler, window=window, ledger=window._ledger, theme=window._theme
        )
        # 批次完成 → 主屏队列刷新 + 状态栏；失败显式报错不当无事发生
        tray.batch_notified.connect(lambda _count: window.refresh_queue())
        tray.batch_failed.connect(
            lambda msg: window.status.showMessage(f"跑批失败：{msg}", 10000)
        )
        window._tray = tray
        window._writer_lock = lock
        tray.refresh_pending()  # 初始气泡/角标（数既有待确认条数）
    except Exception as exc:  # noqa: BLE001 - 开窗优先，错误显式进状态栏
        window.status.showMessage(f"托盘/调度未接入：{exc}")


if __name__ == "__main__":  # pragma: no cover - 人工启动入口
    raise SystemExit(main())
