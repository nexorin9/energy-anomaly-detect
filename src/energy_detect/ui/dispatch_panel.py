"""派单与回执面板（Task 44）：核查单表单 + 确认闸门 + 回执历史 + 待发队列。

责任边界
--------
派单是本产品**唯一产生真实业务状态**的界面动作，所以这一栏的设计只围绕
一条纪律展开：**确认前不得产生任何外发请求**。

因此「确认并派单」是整个主屏**唯一的高权重主按钮**（``role="primary"``），
且默认禁用——必须先勾选「已人工复核」才点亮。其余动作一律次级描边或
幽灵按钮（``role="ghost"``），避免出现两个同权重主按钮。

接的真实业务
------------
* :meth:`DispatchPanel.set_ticket` —— 核查单字段自动带出：标题与建议核查项
  可改，其余（表计/楼栋/科室/期间/能源类型/窗口起止/偏离幅度/方向/异常
  类型/证据行数）只读；
* 「确认并派单」→ :class:`~energy_detect.closure.confirm.ConfirmationGate.confirm`
  （记录确认人与时间戳）→ :meth:`~energy_detect.closure.itsm_client.ItsMClient.dispatch`
  （客户端内置同一确认闸门拦截，未确认零外发——面板不绕过 confirm.py 的闸门）
  → 回执号回填显示；
* :class:`ReceiptHistoryTable` —— 从 ``ledger.query_receipts(meter_id, period)``
  消费：工单号、幂等键摘要（前 12 位，工单号单元格第二行）、派单时间与当前状态；
* :class:`PendingQueueView` —— ``client.list_pending()`` 的重试耗尽条目可见
  （表计/期间/异常类型/最后错误/重试次数），「手动重发」调
  ``resend_pending(pending_id)``，**不静默丢弃**；
* 破坏性操作（驳回为误报 / 撤回未派单）一律先弹 Qt 模态二次确认
  （:class:`QMessageBox`，禁原生 alert/confirm 裸奔），确认后才调
  ``ConfirmationGate.reject_as_false_positive`` / 状态机撤回。

operator（确认人工号）从表单输入带出，缺省为当前系统用户——院内部署按既有
工单系统账号，不建用户表；测试用注入值。
"""

from __future__ import annotations

import getpass
from dataclasses import replace
from typing import Any, Optional, Sequence

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QFont, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from ..closure.confirm import ConfirmGateError, ConfirmationGate
from ..closure.itsm_client import ItsmError, ItsmRetryExhausted
from ..closure.state import IllegalTransitionError, StateMachine, VerdictState
from ..ledger import Ledger
from ..models import Receipt, Ticket
from ..verdict.ticket import ENERGY_TYPE_LABELS
from .queue_table import DIRECTION_LABELS, SHAPE_LABELS, ColumnSpec, SkeletonDelegate
from .theme import Theme, default_theme, font_families, to_qcolor

__all__ = [
    "ConfirmGate",
    "DispatchActions",
    "DispatchForm",
    "DispatchPanel",
    "PendingQueueView",
    "RECEIPT_COLUMNS",
    "ReceiptDelegate",
    "ReceiptHistoryTable",
    "ReceiptModel",
    "receipt_rows_from",
]


def _pixel_size(theme: Theme, key: str) -> int:
    """令牌字号（``font-size.*`` 的 ``Npx`` 字面量）→ Qt 像素值。"""
    return int(str(theme.value(key)).replace("px", "").strip() or 0)


def _state_label(state_value: str | None) -> str:
    """状态字面量 → 中文名（未知状态原样显示，不吞错）。"""
    if not state_value:
        return "—"
    try:
        return VerdictState(state_value).label_zh
    except ValueError:
        return state_value


# ---------------------------------------------------------------------------
# 派单表单
# ---------------------------------------------------------------------------


class DispatchForm(QWidget):
    """核查单表单：标题、建议核查项（可改），以及一组只读关键字段。"""

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.title_edit = QLineEdit(self)
        self.title_edit.setPlaceholderText("核查单标题（自动带出，可改）")
        self.title_edit.setClearButtonEnabled(True)
        layout.addWidget(self._field("标题", self.title_edit))

        self.checks_edit = QPlainTextEdit(self)
        self.checks_edit.setPlaceholderText("建议核查项（每行一条，可改）")
        self.checks_edit.setFixedHeight(64)
        layout.addWidget(self._field("建议核查项", self.checks_edit))

        summary = QWidget(self)
        summary_layout = QGridLayout(summary)
        summary_layout.setContentsMargins(0, 4, 0, 0)
        summary_layout.setHorizontalSpacing(12)
        summary_layout.setVerticalSpacing(4)

        # 只读关键字段（QLabel，非可编辑控件）：表计/楼栋/科室/期间/能源类型/
        # 窗口起止/偏离幅度/方向/异常类型/形态/证据行数
        self.meter_label = QLabel("—", summary)
        self.building_label = QLabel("—", summary)
        self.dept_label = QLabel("—", summary)
        self.period_label = QLabel("—", summary)
        self.energy_label = QLabel("—", summary)
        self.window_label = QLabel("—", summary)
        self.deviation_label = QLabel("—", summary)
        self.direction_label = QLabel("—", summary)
        self.anomaly_label = QLabel("—", summary)
        self.shape_label = QLabel("—", summary)
        self.evidence_label = QLabel("—", summary)
        for widget in (
            self.meter_label,
            self.building_label,
            self.dept_label,
            self.period_label,
            self.energy_label,
            self.window_label,
            self.deviation_label,
            self.direction_label,
            self.anomaly_label,
            self.shape_label,
            self.evidence_label,
        ):
            widget.setProperty("role", "fieldValue")

        # 两列排布：只读关键字段压到五行，给详情区留出高度
        pairs = (
            ("表计", self.meter_label, "楼栋", self.building_label),
            ("科室", self.dept_label, "期间", self.period_label),
            ("能源类型", self.energy_label, "窗口", self.window_label),
            ("偏离幅度", self.deviation_label, "方向", self.direction_label),
            ("异常类型", self.anomaly_label, "形态", self.shape_label),
            ("证据行数", self.evidence_label, None, None),
        )
        for row, (left_name, left_widget, right_name, right_widget) in enumerate(pairs):
            summary_layout.addWidget(self._caption(left_name), row, 0)
            summary_layout.addWidget(left_widget, row, 1)
            if right_name is not None and right_widget is not None:
                summary_layout.addWidget(self._caption(right_name), row, 2)
                summary_layout.addWidget(right_widget, row, 3)
        summary_layout.setColumnStretch(3, 1)
        layout.addWidget(summary)

    def _field(self, caption: str, widget: QWidget) -> QWidget:
        holder = QWidget(self)
        box = QVBoxLayout(holder)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(4)
        label = self._caption(caption)
        box.addWidget(label)
        box.addWidget(widget)
        return holder

    def _caption(self, text: str) -> QLabel:
        label = QLabel(text, self)
        label.setProperty("role", "formLabel")
        return label

    def set_summary(
        self,
        meter_id: str = "—",
        period: str = "—",
        deviation: str = "—",
        direction: str = "—",
        shape: str = "—",
    ) -> None:
        """更新只读关键字段（由选中判定带出）。"""
        self.meter_label.setText(meter_id)
        self.period_label.setText(period)
        self.deviation_label.setText(deviation)
        self.direction_label.setText(direction)
        self.shape_label.setText(shape)

    def set_ticket(self, ticket: Ticket) -> None:
        """核查单字段自动带出：标题/建议核查项可改，其余只读。"""
        self.title_edit.setText(ticket.title)
        self.checks_edit.setPlainText("\n".join(ticket.next_checks))
        self.meter_label.setText(ticket.meter_id)
        self.building_label.setText(ticket.building_code or "—")
        self.dept_label.setText(ticket.dept_code or "—")
        self.period_label.setText(ticket.period)
        self.energy_label.setText(
            ENERGY_TYPE_LABELS.get(ticket.energy_type, ticket.energy_type or "—")
        )
        self.window_label.setText(f"{ticket.window_start} ~ {ticket.window_end}")
        self.deviation_label.setText(f"{ticket.dev_ratio * 100:+.1f}%")
        self.direction_label.setText(DIRECTION_LABELS.get(ticket.direction, "—"))
        self.anomaly_label.setText(ticket.anomaly_type or "—")
        self.shape_label.setText(SHAPE_LABELS.get(ticket.anomaly_type, "偏离"))
        self.evidence_label.setText(f"{len(ticket.evidence_rows)} 行")


# ---------------------------------------------------------------------------
# 确认闸门
# ---------------------------------------------------------------------------


class ConfirmGate(QWidget):
    """人工复核闸门：勾选后主按钮才可点。

    这是界面侧的闸门；服务端侧「确认前零外发请求」由闭环层（id 36）用
    打桩外发客户端断言守住，两边都要有。面板的派单路径**复用**
    :class:`~energy_detect.closure.confirm.ConfirmationGate`（confirm 记录
    确认人与时间戳；ITSM 客户端内置同一闸门的 ``guard_dispatch`` 拦截），
    不在本面板里另造绕过路径。
    """

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        self.checkbox = QCheckBox("已人工复核这条判定", self)
        self.checkbox.toggled.connect(self._on_toggled)
        layout.addWidget(self.checkbox)

        self.hint = QLabel("未勾选前不会向院内工单系统提交任何请求。", self)
        self.hint.setProperty("role", "panelSubtitle")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

    @property
    def confirmed(self) -> bool:
        return self.checkbox.isChecked()

    def set_confirmed(self, value: bool) -> None:
        self.checkbox.setChecked(bool(value))

    def _on_toggled(self, checked: bool) -> None:
        self.hint.setText(
            "已复核，可派单。提交后状态由院内工单系统回执推进。"
            if checked
            else "未勾选前不会向院内工单系统提交任何请求。"
        )


# ---------------------------------------------------------------------------
# 派单动作区
# ---------------------------------------------------------------------------


class DispatchActions(QWidget):
    """派单动作区：表单 + 闸门 + 三个动作按钮。

    「确认并派单」是全屏唯一的主按钮；「驳回为误报」走次级描边（破坏性操作
    另配二次确认），「存草稿」为幽灵按钮。

    骨架阶段只搭容器与状态样式；真实业务接线在 :class:`DispatchPanel`
    （本类的子类）完成。
    """

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self.form = DispatchForm(theme=self._theme, parent=self)
        layout.addWidget(self.form)

        self.gate = ConfirmGate(theme=self._theme, parent=self)
        layout.addWidget(self.gate)

        self.buttons_layout = QHBoxLayout()
        self.buttons_layout.setContentsMargins(0, 0, 0, 0)
        self.buttons_layout.setSpacing(8)

        self.dispatch_button = QPushButton("确认并派单", self)
        self.dispatch_button.setProperty("role", "primary")
        self.dispatch_button.setEnabled(False)
        self.dispatch_button.setToolTip("勾选「已人工复核这条判定」后才可提交")
        self.buttons_layout.addWidget(self.dispatch_button, 1)

        self.reject_button = QPushButton("驳回为误报", self)
        self.reject_button.setToolTip("破坏性操作：点击后需二次确认才生效")
        self.buttons_layout.addWidget(self.reject_button, 0)

        self.draft_button = QPushButton("存草稿", self)
        self.draft_button.setProperty("role", "ghost")
        self.buttons_layout.addWidget(self.draft_button, 0)

        layout.addLayout(self.buttons_layout)

        # 闸门勾选 → 主按钮点亮（界面侧闸门；外发侧还有闭环层拦截兜底）
        self.gate.checkbox.toggled.connect(self.dispatch_button.setEnabled)


# ---------------------------------------------------------------------------
# 派单面板（接真实业务）
# ---------------------------------------------------------------------------


class DispatchPanel(DispatchActions):
    """中栏派单面板：表单 + 确认闸门 + 动作按钮 + 业务接线。

    业务依赖（``ledger`` / ``gate`` / ``client``）可构造时注入，也可事后
    :meth:`attach_business` 接入；未接入时派单点击**零外发**并在消息条显式
    报错，不静默。
    """

    #: 派单成功（载荷为 :class:`~energy_detect.models.Receipt`）
    dispatched = Signal(object)
    #: 驳回为误报生效（载荷为 ConfirmResult）
    rejected = Signal(object)
    #: 撤回未派单生效（载荷为 {"meter_id", "period", "state"}）
    withdrawn = Signal(object)
    #: 外发失败（载荷为错误消息；条目已进待发队列或其他显式失败）
    outbound_failed = Signal(str)
    #: 核查单带出（meter_id, period）——右栏据此刷新回执历史
    ticket_loaded = Signal(str, str)

    def __init__(
        self,
        theme: Optional[Theme] = None,
        *,
        ledger: Optional[Ledger] = None,
        gate: Optional[ConfirmationGate] = None,
        client: Any = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(theme=theme, parent=parent)
        self._ledger = ledger
        self._gate = gate
        self._client = client
        self._ticket: Optional[Ticket] = None

        # 确认人工号（operator）：缺省当前系统用户；院内部署按既有工单系统账号
        operator_holder = QWidget(self)
        operator_box = QVBoxLayout(operator_holder)
        operator_box.setContentsMargins(0, 0, 0, 0)
        operator_box.setSpacing(4)
        operator_caption = QLabel("确认人工号（operator）", operator_holder)
        operator_caption.setProperty("role", "formLabel")
        operator_box.addWidget(operator_caption)
        self.operator_edit = QLineEdit(operator_holder)
        self.operator_edit.setPlaceholderText("院内工单系统账号（确认人与时间戳记入台账审计）")
        self.operator_edit.setText(_current_user_name())
        operator_box.addWidget(self.operator_edit)
        # 插在闸门之后、动作按钮之前
        self.layout().insertWidget(2, operator_holder)

        # 「撤回未派单」：次级描边（破坏性操作，另配二次确认）
        self.withdraw_button = QPushButton("撤回未派单", self)
        self.withdraw_button.setToolTip("把「已派单」撤回为「待核查」（未实际外发前）；需二次确认")
        self.buttons_layout.addWidget(self.withdraw_button, 0)

        # 消息条：回执号回填 / 错误显式（不吞错、不静默）
        self.message_label = QLabel("", self)
        self.message_label.setProperty("role", "notice")
        self.message_label.setWordWrap(True)
        self.message_label.setVisible(False)
        self.layout().addWidget(self.message_label)

        self.dispatch_button.clicked.connect(self._on_dispatch_clicked)
        self.reject_button.clicked.connect(self._on_reject_clicked)
        self.withdraw_button.clicked.connect(self._on_withdraw_clicked)

    # ------------------------------------------------------------------ 接线

    def attach_business(
        self,
        *,
        ledger: Optional[Ledger] = None,
        gate: Optional[ConfirmationGate] = None,
        client: Any = None,
    ) -> None:
        """事后接入业务依赖（主窗口构造后再注入台账/闸门/客户端）。"""
        if ledger is not None:
            self._ledger = ledger
        if gate is not None:
            self._gate = gate
        if client is not None:
            self._client = client

    @property
    def ticket(self) -> Optional[Ticket]:
        """当前带出的核查单（未带出为 None）。"""
        return self._ticket

    def set_ticket(self, ticket: Ticket) -> None:
        """核查单字段自动带出进表单；新单必须重新人工复核（闸门复位）。"""
        self._ticket = ticket
        self.form.set_ticket(ticket)
        self.gate.set_confirmed(False)
        self._set_message(
            f"已带出核查单：{ticket.meter_id} · {ticket.period}"
            f"（{ticket.anomaly_type}）——请人工复核后派单",
            visible=True,
        )
        self.ticket_loaded.emit(ticket.meter_id, ticket.period)

    def current_ticket(self) -> Optional[Ticket]:
        """表单当前值组装的核查单（标题/建议核查项以用户编辑为准）。"""
        if self._ticket is None:
            return None
        title = self.form.title_edit.text().strip() or self._ticket.title
        checks = tuple(
            line.strip()
            for line in self.form.checks_edit.toPlainText().splitlines()
            if line.strip()
        ) or self._ticket.next_checks
        return replace(self._ticket, title=title, next_checks=checks)

    # ------------------------------------------------------------------ 派单

    def _on_dispatch_clicked(self) -> None:
        """确认并派单：confirm（记录确认人+时间戳）→ dispatch（内置闸门拦截）。

        未勾选复核时按钮禁用（界面侧）；即便被绕过，ConfirmationGate 与
        ITSM 客户端的 ``guard_dispatch`` 仍会拦截——未确认零外发。
        """
        ticket = self.current_ticket()
        if ticket is None:
            self._fail("请先从「本班异常」队列选中一条待核查项（未带出核查单）")
            return
        if not self.gate.confirmed:
            self._fail("未勾选「已人工复核这条判定」，不允许派单")
            return
        operator = self.operator_edit.text().strip()
        if not operator:
            self._fail("确认必须带确认人工号（院内工单系统账号），不允许匿名派单")
            return
        if self._gate is None or self._ledger is None:
            self._fail("派单通道未接入：缺少台账 / 确认闸门（attach_business），零外发")
            return
        if self._client is None:
            self._fail("未接入 ITSM 客户端，无法外发（零外发）")
            return

        # 1) 人工确认：待核查 → 已派单；状态机校验 + 审计（确认人与时间戳）
        try:
            result = self._gate.confirm(ticket.meter_id, ticket.period, operator)
        except (ConfirmGateError, IllegalTransitionError) as exc:
            self._fail(f"确认失败：{exc}")
            return

        # 2) 外发：客户端内置同一确认闸门拦截（confirm 已记录审计，此处放行）
        try:
            dispatch = self._client.dispatch(ticket)
        except ItsmRetryExhausted as exc:
            self._set_message(f"外发失败：{exc}", visible=True)
            self.outbound_failed.emit(str(exc))
            return
        except (ConfirmGateError, ItsmError, IllegalTransitionError) as exc:
            self._fail(f"外发失败：{exc}")
            return

        receipt = dispatch.receipt
        self._set_message(
            f"派单成功：工单 {receipt.work_order_no}"
            f"（幂等键 {receipt.idempotency_key[:12]}…），状态由院内工单系统回执推进",
            visible=True,
        )
        # 已派单不能再确认（状态机拦截重复派单）：闸门复位
        self.gate.set_confirmed(False)
        self.dispatched.emit(receipt)

    # ------------------------------------------------------------------ 破坏性操作（二次确认）

    def _on_reject_clicked(self) -> None:
        """驳回为误报：Qt 模态二次确认后才调 ConfirmationGate。"""
        ticket = self.current_ticket()
        if ticket is None:
            self._fail("请先选中一条待核查项")
            return
        operator = self.operator_edit.text().strip()
        if not operator:
            self._fail("驳回为误报必须带操作人（工号）")
            return
        if self._gate is None or self._ledger is None:
            self._fail("确认闸门未接入（attach_business），不生效")
            return
        if not self._ask_yes_no(
            "驳回为误报",
            f"确认将 {ticket.meter_id} · {ticket.period} 驳回为误报？\n"
            "误报记录将写入台账（供污染度回调），且不可再派单。",
        ):
            return
        try:
            result = self._gate.reject_as_false_positive(
                ticket.meter_id, ticket.period, operator
            )
        except (ConfirmGateError, IllegalTransitionError) as exc:
            self._fail(f"驳回失败：{exc}")
            return
        self._set_message(
            f"已驳回为误报：{result.confirmation.operator} · "
            f"{result.confirmation.confirmed_at.strftime('%Y-%m-%d %H:%M')}",
            visible=True,
        )
        self.gate.set_confirmed(False)
        self.rejected.emit(result)

    def _on_withdraw_clicked(self) -> None:
        """撤回未派单：Qt 模态二次确认后走状态机（已派单 → 待核查）留审计。"""
        ticket = self.current_ticket()
        if ticket is None:
            self._fail("请先选中一条待核查项")
            return
        operator = self.operator_edit.text().strip()
        if not operator:
            self._fail("撤回必须带操作人（工号）")
            return
        if self._ledger is None:
            self._fail("台账未接入（attach_business），不生效")
            return
        current = self._ledger.query_verdict_state(ticket.meter_id, ticket.period)
        if current != VerdictState.DISPATCHED.value:
            self._fail(
                f"仅「已派单」记录可撤回（当前状态：{_state_label(current)}）"
            )
            return
        if not self._ask_yes_no(
            "撤回未派单",
            f"确认撤回 {ticket.meter_id} · {ticket.period} 的派单？\n"
            "状态将回到「待核查」，迁移留审计。",
        ):
            return
        try:
            machine = StateMachine(ledger=self._ledger)
            new_state = machine.transition(
                VerdictState(current),
                VerdictState.PENDING_REVIEW,
                f"confirm:{operator}",
                ticket.meter_id,
                ticket.period,
            )
            self._ledger.set_verdict_state(ticket.meter_id, ticket.period, new_state.value)
        except IllegalTransitionError as exc:
            self._fail(f"撤回失败：{exc}")
            return
        self._set_message(
            f"已撤回到「待核查」：{ticket.meter_id} · {ticket.period}", visible=True
        )
        self.gate.set_confirmed(False)
        self.withdrawn.emit(
            {"meter_id": ticket.meter_id, "period": ticket.period, "state": new_state.value}
        )

    def _ask_yes_no(self, title: str, text: str) -> bool:
        """二次确认：Qt 模态对话框（默认「否」，防误触）。"""
        answer = QMessageBox.question(
            self,
            title,
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    # ------------------------------------------------------------------ 消息条

    def _set_message(self, text: str, *, visible: bool = True) -> None:
        self.message_label.setText(text)
        self.message_label.setVisible(visible)

    def _fail(self, text: str) -> None:
        """失败显式报错（不吞错、不静默）。"""
        self._set_message(text, visible=True)


def _current_user_name() -> str:
    """当前系统用户名（operator 缺省值；取不到时回退「当前用户」）。"""
    try:
        name = getpass.getuser().strip()
    except Exception:  # noqa: BLE001 - 环境取不到用户名时不崩
        name = ""
    return name or "当前用户"


# ---------------------------------------------------------------------------
# 回执历史
# ---------------------------------------------------------------------------

#: 回执历史的列定义
RECEIPT_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("work_order_no", "工单号", 146),
    ColumnSpec("dispatched_at", "派单时间", 132, numeric=True),
    ColumnSpec("status", "当前状态", 104, kind="badge"),
    ColumnSpec("checked_by", "核查人", 92),
)


def receipt_rows_from(
    ledger: Ledger, meter_id: str, period: str
) -> list[dict[str, Any]]:
    """从台账回执表组装回执历史行（含幂等键摘要与当前状态）。

    - ``work_order_no`` / ``dispatched_at``（YYYY-MM-DD HH:mm）/ ``status``
      （判定状态机当前状态的中文名）/ ``checked_by``（确认审计里的操作人）；
    - ``idempotency_summary`` 为幂等键前 12 位，由
      :class:`ReceiptDelegate` 画在工单号单元格第二行。
    """
    receipts: Sequence[Receipt] = ledger.query_receipts(meter_id=meter_id, period=period)
    status_text = _state_label(ledger.query_verdict_state(meter_id, period))
    operator = ""
    audits = ledger.query_audit(meter_id=meter_id, period=period, action="human_confirm")
    if audits:
        operator = str(audits[-1].detail.get("operator", "") or "")
    rows: list[dict[str, Any]] = []
    for receipt in receipts:
        rows.append(
            {
                "work_order_no": receipt.work_order_no,
                "idempotency_key": receipt.idempotency_key,
                "idempotency_summary": receipt.idempotency_key[:12],
                "meter_id": receipt.meter_id,
                "period": receipt.period,
                "dispatched_at": receipt.dispatched_at.strftime("%Y-%m-%d %H:%M"),
                "status": status_text,
                "checked_by": operator or "—",
            }
        )
    return rows


class ReceiptModel(QAbstractTableModel):
    """回执历史模型：工单号（含幂等键摘要）、派单时间、当前状态、核查人。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._rows: list[dict[str, object]] = []
        self._skeleton = True
        self._skeleton_rows = 4

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return self._skeleton_rows if self._skeleton else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(RECEIPT_COLUMNS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> object:  # noqa: N802
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            if 0 <= section < len(RECEIPT_COLUMNS):
                return RECEIPT_COLUMNS[section].title
            return None
        return section + 1

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> object:
        if not index.isValid():
            return None
        if self._skeleton:
            return None
        row = self._rows[index.row()]
        spec = RECEIPT_COLUMNS[index.column()]
        if role == Qt.ItemDataRole.DisplayRole:
            value = row.get(spec.key, "")
            return "" if value is None else str(value)
        if role == Qt.ItemDataRole.ToolTipRole and spec.key == "work_order_no":
            key = str(row.get("idempotency_key", "") or "")
            if key:
                return f"幂等键：{key}"
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole:
            if spec.numeric:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        if role == Qt.ItemDataRole.FontRole and spec.numeric:
            # 数值列等宽数字（tabular-nums 的 Qt 等效做法：等宽字体）
            font = QFont()
            font.setFamilies(font_families(default_theme(), "font.mono"))
            return font
        return None

    @property
    def skeleton(self) -> bool:
        return self._skeleton

    def column_spec(self, column: int) -> ColumnSpec:
        return RECEIPT_COLUMNS[column]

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


class ReceiptDelegate(SkeletonDelegate):
    """回执历史 delegate：工单号单元格画两行——工单号 + 幂等键摘要（前 12 位）。

    颜色与字号全部走令牌（``color.text`` / ``color.text-secondary`` /
    ``font-size.sm`` / ``font-size.2xs``），不写裸色值；骨架模式回落到
    :class:`SkeletonDelegate` 的占位绘制。
    """

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        model = index.model()
        if getattr(model, "skeleton", False):
            super().paint(painter, option, index)
            return
        if model.column_spec(index.column()).key == "work_order_no":
            rows = model.rows()
            if 0 <= index.row() < len(rows):
                self._paint_work_order(painter, option, rows[index.row()])
                return
        super().paint(painter, option, index)

    def _paint_work_order(self, painter: QPainter, option, row: dict[str, Any]) -> None:
        theme = self._theme
        rect = option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        work_order_no = str(row.get("work_order_no", "") or "")
        summary = str(row.get("idempotency_summary", "") or "")

        first = QFont()
        first.setFamilies(font_families(theme, "font.sans"))
        first.setPixelSize(_pixel_size(theme, "font-size.sm"))
        second = QFont()
        second.setFamilies(font_families(theme, "font.mono"))
        second.setPixelSize(_pixel_size(theme, "font-size.2xs"))

        half = rect.height() // 2
        painter.setPen(to_qcolor(theme, "color.text"))
        painter.setFont(first)
        painter.drawText(
            rect.adjusted(8, 1, -4, -half),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            work_order_no,
        )
        if summary:
            painter.setPen(to_qcolor(theme, "color.text-secondary"))
            painter.setFont(second)
            painter.drawText(
                rect.adjusted(8, -half, -4, -1),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                f"幂等 {summary}",
            )
        painter.restore()


class ReceiptHistoryTable(QTableView):
    """回执历史：已派单工单的编号、幂等键摘要、派单时间、当前状态、核查人。"""

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()

        self.model = ReceiptModel(parent=self)
        self.setModel(self.model)
        self.setItemDelegate(ReceiptDelegate(theme=self._theme, parent=self))

        self.setObjectName("receiptTable")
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
        for index, spec in enumerate(RECEIPT_COLUMNS):
            self.setColumnWidth(index, spec.width)

    def set_rows(self, rows: Sequence[dict[str, object]]) -> None:
        self.model.set_rows(rows)

    def clear_rows(self) -> None:
        self.model.clear_rows()


# ---------------------------------------------------------------------------
# 待发队列
# ---------------------------------------------------------------------------


class PendingQueueView(QWidget):
    """待发队列：重试耗尽、需人工重发的条目（可见、可手动重发，不静默丢弃）。

    条目来自 ``ItsMClient.list_pending()``（台账 ``pending_send`` 表）：
    表计 / 期间 / 异常类型 / 最后错误 / 重试次数；选中后点「手动重发选中」
    发射 :attr:`resend_requested`（载荷为条目 id），由接线方调
    ``resend_pending(pending_id)``。
    """

    resend_requested = Signal(int)

    def __init__(self, theme: Optional[Theme] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme or default_theme()
        self._pending_ids: list[int] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(8)

        self.list_widget = QListWidget(self)
        self.list_widget.setObjectName("pendingQueue")
        self.list_widget.setMinimumHeight(72)
        self.list_widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.list_widget.currentRowChanged.connect(lambda _row: self._refresh_state())
        outer.addWidget(self.list_widget, 1)

        bottom = QHBoxLayout()
        bottom.setContentsMargins(0, 0, 0, 0)
        bottom.setSpacing(8)
        self.hint = QLabel(self)
        self.hint.setProperty("role", "panelSubtitle")
        self.hint.setWordWrap(True)
        bottom.addWidget(self.hint, 1)
        self.resend_button = QPushButton("手动重发选中", self)
        self.resend_button.setProperty("role", "ghost")
        self.resend_button.setToolTip("重发台账里重试耗尽的派单条目（不静默丢弃）")
        self.resend_button.setEnabled(False)
        self.resend_button.clicked.connect(self._on_resend_clicked)
        bottom.addWidget(self.resend_button, 0)
        outer.addLayout(bottom)

        self._refresh_state()

    # ------------------------------------------------------------------ 数据

    def set_entries(self, entries: Sequence[str]) -> None:
        """骨架兼容接口：纯文本条目（无 pending id，重发按钮不点亮）。"""
        self.list_widget.clear()
        self._pending_ids = []
        for entry in entries:
            self.list_widget.addItem(str(entry))
        self._refresh_state()

    def set_pending_entries(self, entries: Sequence[dict[str, Any]]) -> None:
        """灌入 ``list_pending()`` 的真实待发条目（含行 id，可手动重发）。"""
        self.list_widget.clear()
        self._pending_ids = []
        for row in entries:
            text = (
                f"{row.get('meter_id', '—')} · {row.get('period', '—')}"
                f" · {row.get('anomaly_type', '—')}"
                f" · {row.get('last_error', '—')}"
                f" · 重试 {row.get('attempts', 0)} 次"
            )
            self.list_widget.addItem(text)
            try:
                self._pending_ids.append(int(row.get("id", 0)))
            except (TypeError, ValueError):
                self._pending_ids.append(0)
        self._refresh_state()

    def count(self) -> int:
        return self.list_widget.count()

    def selected_pending_id(self) -> Optional[int]:
        row = self.list_widget.currentRow()
        if 0 <= row < len(self._pending_ids):
            return self._pending_ids[row]
        return None

    # ------------------------------------------------------------------ 内部

    def _on_resend_clicked(self) -> None:
        pending_id = self.selected_pending_id()
        if pending_id is not None:
            self.resend_requested.emit(pending_id)

    def _refresh_state(self) -> None:
        has_items = self.list_widget.count() > 0
        self.hint.setText(
            "待发队列为空：派单条目均已外发成功。"
            if not has_items
            else "重试耗尽的条目不会静默丢弃：选中后点「手动重发选中」。"
        )
        self.resend_button.setEnabled(has_items and self.selected_pending_id() is not None)
