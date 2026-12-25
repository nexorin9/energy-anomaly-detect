"""Task 44 验收：派单与回执面板（离屏 Qt）。

三类核心断言 + 扩展：

1. **确认闸门不可绕过**：未勾选「已人工复核」时「确认并派单」禁用；
   未确认点击 → 打桩外发客户端零调用（零外发）；勾选后点击 → 恰好 1 次，
   且确认审计记录确认人与时间戳。
2. **回执号回填显示**：派单成功后 ReceiptHistoryTable 出现 work_order_no +
   幂等键摘要（前 12 位），从 ``ledger.query_receipts`` 消费。
3. **扩展**：表单自动带出核查单字段（标题/建议核查项可改、其余只读）、
   待发队列可见 + 手动重发调 ``resend_pending``、破坏性操作二次确认
   （驳回误报需确认才生效、撤回未派单需确认才生效）、一屏一个主角
   （全屏唯一 role="primary" 是「确认并派单」）、离屏渲染不崩 + QSS
   无解析错误（grab 截图）。
"""

from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from datetime import datetime

import pytest
from PySide6.QtWidgets import QLabel, QMessageBox
from PySide6.QtCore import Qt

from energy_detect.closure.confirm import ConfirmationGate
from energy_detect.closure.itsm_client import DispatchResult, idempotency_key
from energy_detect.ledger import Ledger
from energy_detect.models import CN_TZ, EvidenceRow, Receipt, Ticket, Verdict
from energy_detect.ui.dispatch_panel import (
    DispatchPanel,
    PendingQueueView,
    ReceiptHistoryTable,
    receipt_rows_from,
)
from energy_detect.ui.main_window import MainWindow
from energy_detect.ui.theme import apply_theme, default_theme

pytestmark = pytest.mark.usefixtures("qapp")


# --------------------------------------------------------------------- 夹具


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture(scope="module")
def themed_app(qapp):
    apply_theme(qapp, default_theme())
    return qapp


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(tmp_path / "dispatch.sqlite3")
    led.migrate()
    yield led
    led.close()


def _verdict(meter_id: str = "E-M-201", period: str = "2026-10") -> Verdict:
    return Verdict(
        meter_id=meter_id,
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        period=period,
        read_ts=datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ),
        current_value=7500.0,
        baseline_mean=5100.0,
        baseline_periods=("2026-08", "2026-09"),
        dev_ratio=0.471,
        dev_pct=47.1,
        direction="high",
        threshold=0.30,
        detector_name="spectral_residual",
        source_row=16,
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        outcome="anomaly",
        shape="step",
        detector_plan={
            "detector_name": "spectral_residual",
            "contamination": 0.1,
            "source": "kb_default",
        },
    )


def _ticket(meter_id: str = "E-M-201", period: str = "2026-10") -> Ticket:
    return Ticket(
        title=f"{meter_id} {period} 用电偏高核查",
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        meter_id=meter_id,
        period=period,
        energy_type="electric",
        window_start="2026-10-01",
        window_end="2026-10-31",
        dev_ratio=0.471,
        direction="high",
        anomaly_type="deviation_high",
        hypothesis=("疑似夜间空调启停变化",),
        next_checks=("查该楼层夜间空调启停记录",),
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        detector_plan={
            "detector_name": "spectral_residual",
            "contamination": 0.1,
            "source": "kb_default",
        },
        reported_by="能源管理岗-张某",
        reported_at=datetime(2026, 11, 2, 9, 30, tzinfo=CN_TZ),
    )


class StubClient:
    """打桩外发客户端：只计数与落回执，不发任何真实请求。"""

    def __init__(self, ledger: Ledger) -> None:
        self.ledger = ledger
        self.dispatch_calls = 0
        self.last_ticket: Ticket | None = None
        self.resend_calls: list[int] = []
        self.pending: list[dict] = []

    def dispatch(self, ticket: Ticket) -> DispatchResult:
        self.dispatch_calls += 1
        self.last_ticket = ticket
        key = idempotency_key(ticket.meter_id, ticket.period, ticket.anomaly_type)
        receipt = Receipt(
            work_order_no="WO-TEST-0001",
            idempotency_key=key,
            status="accepted",
            meter_id=ticket.meter_id,
            period=ticket.period,
            anomaly_type=ticket.anomaly_type,
            request_body=json.dumps(ticket.to_body(), ensure_ascii=False),
            dispatched_at=datetime.now(CN_TZ),
        )
        self.ledger.save_receipt(receipt)
        return DispatchResult(receipt=receipt, idempotent_replay=False)

    def list_pending(self) -> list[dict]:
        return list(self.pending)

    def resend_pending(self, pending_id: int) -> DispatchResult:
        self.resend_calls.append(pending_id)
        row = next((r for r in self.pending if r["id"] == pending_id), None)
        if row is None:
            raise AssertionError(f"待发队列 #{pending_id} 不存在")
        key = row["idempotency_key"]
        receipt = Receipt(
            work_order_no="WO-TEST-0002",
            idempotency_key=key,
            status="accepted",
            meter_id=row["meter_id"],
            period=row["period"],
            anomaly_type=row.get("anomaly_type", ""),
            dispatched_at=datetime.now(CN_TZ),
        )
        self.ledger.save_receipt(receipt)
        self.pending = [r for r in self.pending if r["id"] != pending_id]
        return DispatchResult(receipt=receipt, idempotent_replay=False,
                              pending_send_id=pending_id)


@pytest.fixture()
def panel(qapp, themed_app, ledger):
    """接了台账/闸门/打桩客户端的派单面板。"""
    gate = ConfirmationGate(ledger)
    stub = StubClient(ledger)
    widget = DispatchPanel(ledger=ledger, gate=gate, client=stub)
    widget.resize(560, 720)
    yield widget
    widget.close()
    widget.deleteLater()


# ------------------------------------------------- 核心断言一：确认闸门不可绕过


class TestConfirmGateGating:
    def test_dispatch_button_disabled_until_reviewed(self, panel) -> None:
        assert panel.dispatch_button.isEnabled() is False, "未勾选人工复核时不允许派单"
        panel.gate.set_confirmed(True)
        assert panel.dispatch_button.isEnabled() is True, "勾选后主按钮点亮"
        panel.gate.set_confirmed(False)
        assert panel.dispatch_button.isEnabled() is False

    def test_unchecked_click_zero_outbound(self, panel, ledger) -> None:
        """未勾选 → 零外发：按钮禁用点不动，即便硬闯处理器也被闸门拦下。"""
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("张某")

        panel.dispatch_button.click()  # 禁用状态：无效果
        panel._on_dispatch_clicked()  # 硬闯处理器：未勾选同样拦截
        assert panel._client.dispatch_calls == 0
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "pending_review"
        audits = ledger.query_audit(meter_id="E-M-201", period="2026-10",
                                    action="human_confirm")
        assert audits == [], "未确认不得产生确认审计"

    def test_checked_dispatch_calls_stub_exactly_once(self, panel, ledger) -> None:
        """勾选 → 点确认并派单 → 桩调用恰好 1 次，确认记录确认人与时间戳。"""
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("张某")
        panel.gate.set_confirmed(True)

        panel.dispatch_button.click()

        assert panel._client.dispatch_calls == 1
        assert panel._client.last_ticket.meter_id == "E-M-201"
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "dispatched"
        audits = ledger.query_audit(meter_id="E-M-201", period="2026-10",
                                    action="human_confirm")
        assert len(audits) == 1
        assert audits[0].actor == "confirm:张某"
        assert audits[0].detail["operator"] == "张某"
        assert audits[0].detail["confirmed_at"]
        # 派单后闸门复位：已派单不能再确认（状态机拦截重复派单）
        assert panel.gate.confirmed is False
        assert panel.dispatch_button.isEnabled() is False

    def test_empty_operator_rejected_without_outbound(self, panel, ledger) -> None:
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("  ")
        panel.gate.set_confirmed(True)
        panel.dispatch_button.click()
        assert panel._client.dispatch_calls == 0
        assert "确认人工号" in panel.message_label.text()


# ------------------------------------------------- 核心断言二：回执号回填显示


class TestReceiptBackfill:
    def test_receipt_table_shows_work_order_and_key_summary(self, panel, ledger) -> None:
        receipts = ReceiptHistoryTable()
        panel.dispatched.connect(
            lambda r: receipts.set_rows(receipt_rows_from(ledger, r.meter_id, r.period))
        )
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("张某")
        panel.gate.set_confirmed(True)

        panel.dispatch_button.click()

        rows = receipts.model.rows()
        assert len(rows) == 1
        assert rows[0]["work_order_no"] == "WO-TEST-0001"
        expected_key = idempotency_key("E-M-201", "2026-10", "deviation_high")
        assert rows[0]["idempotency_summary"] == expected_key[:12]
        assert rows[0]["status"] == "已派单"
        assert rows[0]["checked_by"] == "张某"
        # 消息条也回填回执号（用户可见）
        assert "WO-TEST-0001" in panel.message_label.text()
        assert expected_key[:12] in panel.message_label.text()
        # 模型显示文本：工单号 + 幂等键摘要（delegate 两行绘制的数据源）
        index = receipts.model.index(0, 0)
        assert receipts.model.data(index) == "WO-TEST-0001"
        assert receipts.model.data(
            index, int(Qt.ItemDataRole.ToolTipRole)
        ) == f"幂等键：{expected_key}"

    def test_dispatched_at_formatted(self, panel, ledger) -> None:
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("张某")
        panel.gate.set_confirmed(True)
        panel.dispatch_button.click()
        rows = receipt_rows_from(ledger, "E-M-201", "2026-10")
        assert len(rows) == 1
        dispatched_at = rows[0]["dispatched_at"]
        assert len(dispatched_at) == 16 and dispatched_at[4] == "-" and dispatched_at[10] == " "


# ------------------------------------------------- 扩展：表单自动带出


class TestFormAutofill:
    def test_ticket_fields_autofilled(self, panel) -> None:
        panel.set_ticket(_ticket())
        form = panel.form
        # 标题 / 建议核查项：可改（非只读、启用）
        assert form.title_edit.text() == "E-M-201 2026-10 用电偏高核查"
        assert form.title_edit.isEnabled() and not form.title_edit.isReadOnly()
        assert "查该楼层夜间空调启停记录" in form.checks_edit.toPlainText()
        assert form.checks_edit.isEnabled() and not form.checks_edit.isReadOnly()
        # 其余只读关键字段（QLabel 带出）
        assert form.meter_label.text() == "E-M-201"
        assert form.building_label.text() == "门诊𬭸楼"
        assert form.dept_label.text() == "KF-01"
        assert form.period_label.text() == "2026-10"
        assert form.energy_label.text() == "用电"
        assert form.window_label.text() == "2026-10-01 ~ 2026-10-31"
        assert form.deviation_label.text() == "+47.1%"
        assert form.direction_label.text() == "偏高"
        assert form.anomaly_label.text() == "deviation_high"
        assert form.evidence_label.text() == "1 行"
        read_only_widgets = (
            form.meter_label, form.building_label, form.dept_label,
            form.period_label, form.energy_label, form.window_label,
            form.deviation_label, form.direction_label, form.anomaly_label,
            form.evidence_label,
        )
        assert all(isinstance(w, QLabel) for w in read_only_widgets)

    def test_new_ticket_resets_gate(self, panel, ledger) -> None:
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.gate.set_confirmed(True)
        assert panel.dispatch_button.isEnabled() is True
        # 换一条核查单 → 必须重新人工复核
        panel.set_ticket(_ticket("E-M-202", "2026-10"))
        assert panel.gate.confirmed is False
        assert panel.dispatch_button.isEnabled() is False

    def test_edited_title_flows_to_outbound(self, panel, ledger) -> None:
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("张某")
        panel.form.title_edit.setText("E-M-201 2026-10 用电偏高核查（修订）")
        panel.gate.set_confirmed(True)
        panel.dispatch_button.click()
        assert panel._client.dispatch_calls == 1
        assert panel._client.last_ticket.title == "E-M-201 2026-10 用电偏高核查（修订）"


# ------------------------------------------------- 扩展：待发队列可见 + 手动重发


class TestPendingQueue:
    def test_pending_entries_visible_and_resend_called(self, qapp, themed_app, ledger) -> None:
        stub = StubClient(ledger)
        stub.pending = [
            {
                "id": 7,
                "idempotency_key": idempotency_key("E-M-203", "2026-10", "drift"),
                "meter_id": "E-M-203",
                "period": "2026-10",
                "anomaly_type": "drift",
                "last_error": "HTTP_500",
                "attempts": 3,
                "ticket_body": "{}",
            }
        ]
        gate = ConfirmationGate(ledger)
        window = MainWindow()
        window.attach_business(ledger=ledger, gate=gate, client=stub)
        try:
            assert window.pending_queue.count() == 1
            item_text = window.pending_queue.list_widget.item(0).text()
            assert "E-M-203" in item_text and "2026-10" in item_text
            assert "drift" in item_text and "HTTP_500" in item_text and "重试 3 次" in item_text

            window.pending_queue.list_widget.setCurrentRow(0)
            assert window.pending_queue.resend_button.isEnabled() is True
            window.pending_queue.resend_button.click()
            assert stub.resend_calls == [7]
            # 重发成功 → 队列清空、回执落表、状态栏回填
            assert window.pending_queue.count() == 0
            assert window.receipt_table.model.rowCount() == 1
        finally:
            window.close()
            window.deleteLater()

    def test_resend_button_is_not_primary(self, qapp, themed_app, ledger) -> None:
        queue = PendingQueueView()
        assert queue.resend_button.property("role") == "ghost"
        assert queue.count() == 0
        queue.set_entries(["E-M-203 · 2026-10 · 重试 3 次未成功"])  # 骨架兼容接口
        assert queue.count() == 1


# ------------------------------------------------- 扩展：破坏性操作二次确认


class TestDestructiveConfirmation:
    def _patch_question(self, monkeypatch, answer, calls):
        def fake_question(parent, title, text, *args, **kwargs):
            calls.append((title, text))
            return answer

        monkeypatch.setattr(QMessageBox, "question", staticmethod(fake_question))

    def test_reject_requires_confirmation_to_take_effect(self, panel, ledger, monkeypatch) -> None:
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("李某")

        calls: list = []
        # 第一次：选「否」→ 不生效
        self._patch_question(monkeypatch, QMessageBox.StandardButton.No, calls)
        panel.reject_button.click()
        assert len(calls) == 1, "驳回为误报必须弹二次确认"
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "pending_review"
        audits = ledger.query_audit(meter_id="E-M-201", period="2026-10",
                                    action="false_positive_record")
        assert audits == []

        # 第二次：选「是」→ 生效，误报记录进台账
        self._patch_question(monkeypatch, QMessageBox.StandardButton.Yes, calls)
        panel.reject_button.click()
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "false_positive"
        audits = ledger.query_audit(meter_id="E-M-201", period="2026-10",
                                    action="false_positive_record")
        assert len(audits) == 1
        assert audits[0].detail["operator"] == "李某"
        # 驳回不算确认：闭环层确认闸门仍判未确认（外发会被拦截）
        assert panel._gate.is_confirmed("E-M-201", "2026-10") is False

    def test_withdraw_requires_confirmation(self, panel, ledger, monkeypatch) -> None:
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("张某")
        panel.gate.set_confirmed(True)
        panel.dispatch_button.click()
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "dispatched"

        calls: list = []
        self._patch_question(monkeypatch, QMessageBox.StandardButton.No, calls)
        panel.withdraw_button.click()
        assert len(calls) == 1, "撤回未派单必须弹二次确认"
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "dispatched"

        self._patch_question(monkeypatch, QMessageBox.StandardButton.Yes, calls)
        panel.withdraw_button.click()
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "pending_review"
        transitions = ledger.query_audit(meter_id="E-M-201", period="2026-10",
                                         action="state_transition")
        assert any(t.detail.get("applied") is True for t in transitions)

    def test_withdraw_only_from_dispatched(self, panel, ledger, monkeypatch) -> None:
        ledger.save_verdict(_verdict())
        panel.set_ticket(_ticket())
        panel.operator_edit.setText("张某")
        calls: list = []
        self._patch_question(monkeypatch, QMessageBox.StandardButton.Yes, calls)
        panel.withdraw_button.click()
        # 待核查状态不可撤回，且不应弹确认框
        assert calls == []
        assert "已派单" in panel.message_label.text()


# ------------------------------------------------- 扩展：一屏一个主角 + 渲染


class TestSinglePrimaryAndRendering:
    def test_only_one_primary_button_on_main_window(self, qapp, themed_app, ledger) -> None:
        window = MainWindow()
        try:
            primary = window.primary_buttons()
            assert len(primary) == 1, f"同屏出现了 {len(primary)} 个主按钮"
            assert primary[0].text() == "确认并派单"
            assert primary[0].property("role") == "primary"
            # 其余动作降级：驳回=次级描边（role 缺省）、草稿/重发=ghost
            assert window.dispatch_actions.reject_button.property("role") is None
            assert window.dispatch_actions.withdraw_button.property("role") is None
            assert window.dispatch_actions.draft_button.property("role") == "ghost"
            assert window.pending_queue.resend_button.property("role") == "ghost"
        finally:
            window.close()
            window.deleteLater()

    def test_offscreen_render_does_not_crash(self, panel, qapp, themed_app, capfd) -> None:
        panel.set_ticket(_ticket())
        panel.gate.set_confirmed(True)
        panel.resize(560, 720)
        pixmap = panel.grab()
        assert not pixmap.isNull()
        assert pixmap.width() > 0 and pixmap.height() > 0

        receipts = ReceiptHistoryTable()
        receipts.set_rows(
            receipt_rows_from(panel._ledger, "E-M-201", "2026-10")
            or [
                {
                    "work_order_no": "WO-X",
                    "idempotency_summary": "abcdef012345",
                    "dispatched_at": "2026-11-02 09:30",
                    "status": "已派单",
                    "checked_by": "张某",
                }
            ]
        )
        pixmap = receipts.grab()
        assert not pixmap.isNull()

        noise = " ".join(capfd.readouterr())
        assert "Could not parse stylesheet" not in noise
        assert "Unknown property" not in noise

    def test_main_window_renders_with_business_attached(
        self, qapp, themed_app, ledger, capfd
    ) -> None:
        stub = StubClient(ledger)
        window = MainWindow()
        window.attach_business(ledger=ledger, gate=ConfirmationGate(ledger), client=stub)
        try:
            pixmap = window.grab()
            assert not pixmap.isNull()
            noise = " ".join(capfd.readouterr())
            assert "Could not parse stylesheet" not in noise
            assert "Unknown property" not in noise
        finally:
            window.close()
            window.deleteLater()
