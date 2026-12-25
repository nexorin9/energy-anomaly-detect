"""Task 39 验收：从 ITSM 读回巡检结论（正常读回 / 状态映射 / 非法推进拒绝 / 失败不推进）。"""

from __future__ import annotations

import json
from datetime import datetime

import httpx
import pytest
from pytest_httpserver import HTTPServer

from energy_detect.closure.receipts import (
    ItsmReceiptError,
    ReceiptNotFound,
    ReceiptSync,
)
from energy_detect.closure.state import IllegalTransitionError, VerdictState
from energy_detect.ledger import Ledger
from energy_detect.models import CN_TZ, EvidenceRow, Verdict

TOKEN = "test-itsm-token-not-real"


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(tmp_path / "receipts.sqlite3")
    led.migrate()
    yield led
    led.close()


def _verdict(meter_id: str = "E-M-201", period: str = "2026-10") -> Verdict:
    return Verdict(
        meter_id=meter_id, building_code="门诊𬭸楼", dept_code="KF-01",
        energy_type="electric", unit="kWh", period=period,
        read_ts=datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ),
        current_value=7500.0, baseline_mean=5100.0,
        baseline_periods=("2026-08", "2026-09"), dev_ratio=0.471, dev_pct=47.1,
        direction="high", threshold=0.30, detector_name="spectral_residual", source_row=16,
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        outcome="anomaly",
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
    )


def _dispatched(ledger, meter_id: str = "E-M-201", period: str = "2026-10"):
    """落判定并推进到已派单（模拟确认闸门已过）。"""
    ledger.save_verdict(_verdict(meter_id, period))
    ledger.set_verdict_state(meter_id, period, VerdictState.DISPATCHED.value)


@pytest.fixture()
def httpserver():
    server = HTTPServer(host="127.0.0.1", port=0)
    server.start()
    yield server
    server.stop()


def _get_handler(httpserver, work_order_no: str, status: int, payload: dict):
    recorded: list = []

    def handler(request):
        recorded.append(request)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        from werkzeug import Response

        return Response(body, status=status, mimetype="application/json")

    httpserver.expect_request(method="GET", uri=f"/api/v1/work-orders/{work_order_no}").respond_with_handler(handler)
    return recorded


class StubGetClient:
    """脚本化桩 GET 客户端（404/5xx/超时序列）。"""

    def __init__(self, responses: list):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.default = _FakeResp(500, {"error": "down"})

    def get(self, url, headers=None):
        self.calls.append({"url": url, "headers": headers})
        item = self.responses.pop(0) if self.responses else self.default
        if isinstance(item, Exception):
            raise item
        return item


class _FakeResp:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload or {})

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _sync(ledger, httpserver=None, stub=None, **kwargs) -> ReceiptSync:
    base = f"http://127.0.0.1:{httpserver.port}" if httpserver else "http://itsm.invalid"
    return ReceiptSync(
        ledger, base_url=base, token=TOKEN,
        http_client=stub, sleep=lambda s: None, retry_base_s=0.001, max_retries=3,
        **kwargs,
    )


class TestNormalReadback:
    def test_completed_maps_to_inspected_and_records_conclusion(self, ledger, httpserver):
        _dispatched(ledger)
        _get_handler(httpserver, "WO-2026-0007", 200, {
            "work_order_no": "WO-2026-0007",
            "status": "completed",
            "conclusion": "确认为夜间空调常开，已整改",
            "checked_by": "巡检-李某",
        })
        sync = _sync(ledger, httpserver=httpserver)
        result = sync.sync("WO-2026-0007", "E-M-201", "2026-10",
                           anomaly_type="deviation_high", window_start="2026-10-01")
        assert result.from_state == VerdictState.DISPATCHED
        assert result.to_state == VerdictState.INSPECTED
        assert result.conclusion_recorded is True
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "inspected"
        # 巡检结论写回经验库（id 38 落库）
        from energy_detect.closure.experience import retrieve_conclusion

        got = retrieve_conclusion(ledger, "E-M-201", anomaly_type="deviation_high")
        assert got is not None
        assert got.conclusion == "确认为夜间空调常开，已整改"
        assert got.work_order_no == "WO-2026-0007"
        assert got.checked_by == "巡检-李某"

    def test_closed_maps_after_inspected(self, ledger, httpserver):
        """closed → 已结案：先 completed（已派单→已核查）再 closed（已核查→已结案）。"""
        from werkzeug import Response

        _dispatched(ledger)
        # 序列型 handler：第一次回 completed，第二次回 closed
        responses = [
            {"work_order_no": "WO-1", "status": "completed"},
            {"work_order_no": "WO-1", "status": "closed"},
        ]
        counter = {"i": 0}

        def handler(request):
            payload = responses[min(counter["i"], len(responses) - 1)]
            counter["i"] += 1
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            return Response(body, status=200, mimetype="application/json")

        httpserver.expect_request(method="GET", uri="/api/v1/work-orders/WO-1").respond_with_handler(handler)
        sync = _sync(ledger, httpserver=httpserver)
        r1 = sync.sync("WO-1", "E-M-201", "2026-10")
        assert r1.to_state == VerdictState.INSPECTED
        r2 = sync.sync("WO-1", "E-M-201", "2026-10")
        assert r2.to_state == VerdictState.CLOSED
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "closed"

    def test_unmapped_status_no_advance(self, ledger, httpserver):
        _dispatched(ledger)
        _get_handler(httpserver, "WO-2", 200, {"work_order_no": "WO-2", "status": "processing"})
        sync = _sync(ledger, httpserver=httpserver)
        result = sync.sync("WO-2", "E-M-201", "2026-10")
        assert result.to_state is None
        assert "不映射" in result.note or "未推进" in result.note
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "dispatched"


class TestIllegalAdvanceRejected:
    def test_closed_receipt_on_dispatched_rejected(self, ledger, httpserver):
        """非法推进拒绝：已派单 + closed 回执（跳过已核查）→ 状态机拒绝并留审计。"""
        _dispatched(ledger)
        _get_handler(httpserver, "WO-3", 200, {"work_order_no": "WO-3", "status": "closed"})
        sync = _sync(ledger, httpserver=httpserver)
        with pytest.raises(IllegalTransitionError):
            sync.sync("WO-3", "E-M-201", "2026-10")
        # 留在原状态
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "dispatched"
        # 被拒审计留痕（谁/何时/从哪到哪/被拒原因）
        audits = ledger.query_audit(meter_id="E-M-201", period="2026-10",
                                    action="state_transition")
        rejected = [a for a in audits if a.detail.get("applied") is False]
        assert rejected
        assert rejected[0].reason

    def test_terminal_state_receipt_rejected(self, ledger, httpserver):
        """终态（已结案）再收回执 → 拒绝推进。"""
        _dispatched(ledger)
        ledger.set_verdict_state("E-M-201", "2026-10", VerdictState.CLOSED.value)
        _get_handler(httpserver, "WO-4", 200, {"work_order_no": "WO-4", "status": "completed"})
        sync = _sync(ledger, httpserver=httpserver)
        with pytest.raises(IllegalTransitionError):
            sync.sync("WO-4", "E-M-201", "2026-10")
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "closed"


class TestReadbackFailureNoAdvance:
    def test_404_not_found_stays(self, ledger, httpserver):
        _dispatched(ledger)
        _get_handler(httpserver, "WO-X", 404, {"error": "not found"})
        sync = _sync(ledger, httpserver=httpserver)
        with pytest.raises(ReceiptNotFound) as exc_info:
            sync.sync("WO-X", "E-M-201", "2026-10")
        assert exc_info.value.error_code == "ITSM_RECEIPT_NOT_FOUND"
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "dispatched"

    def test_5xx_exhausted_stays(self, ledger):
        _dispatched(ledger)
        stub = StubGetClient([_FakeResp(503, {"error": "down"})] * 10)
        sync = _sync(ledger, stub=stub)
        with pytest.raises(ItsmReceiptError):
            sync.sync("WO-5", "E-M-201", "2026-10")
        assert len(stub.calls) == 4  # 1 + 3 次重试
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "dispatched"

    def test_timeout_stays(self, ledger):
        _dispatched(ledger)
        stub = StubGetClient([httpx.TimeoutException("t")] * 10)
        sync = _sync(ledger, stub=stub)
        with pytest.raises(ItsmReceiptError):
            sync.sync("WO-6", "E-M-201", "2026-10")
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "dispatched"

    def test_no_verdict_record_raises(self, ledger, httpserver):
        _get_handler(httpserver, "WO-7", 200, {"work_order_no": "WO-7", "status": "completed"})
        sync = _sync(ledger, httpserver=httpserver)
        with pytest.raises(ItsmReceiptError):
            sync.sync("WO-7", "E-M-999", "2026-10")

    def test_missing_endpoint_or_token(self, ledger, monkeypatch):
        monkeypatch.delenv("ITSM_TOKEN", raising=False)
        sync = ReceiptSync(ledger, base_url="http://itsm.invalid", token="",
                           sleep=lambda s: None)
        with pytest.raises(ItsmReceiptError) as exc_info:
            sync.sync("WO-8", "E-M-201", "2026-10")
        assert "ITSM_TOKEN" in str(exc_info.value)