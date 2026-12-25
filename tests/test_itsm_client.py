"""Task 37 验收：ITSM 幂等写回客户端。

断言：请求体字段与规范逐字段一致、Idempotency-Key 值可复算、409 幂等命中返回
同一回执号、待发队列在重试耗尽后可重发、确认闸门内置拦截（未确认零外发）。
协议替身：pytest_httpserver（真实 HTTP 经 httpx.Client）+ 脚本化桩客户端（超时/序列）。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

import httpx
import pytest
from pytest_httpserver import HTTPServer

from energy_detect.closure.confirm import ConfirmGateError, ConfirmationGate
from energy_detect.closure.itsm_client import (
    ItsmError,
    ItsmFieldInvalid,
    ItsmRetryExhausted,
    ItsMClient,
    idempotency_key,
)
from energy_detect.ledger import Ledger
from energy_detect.models import CN_TZ, EvidenceRow, Ticket, Verdict

TOKEN = "test-itsm-token-not-real"


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(tmp_path / "itsm.sqlite3")
    led.migrate()
    yield led
    led.close()


def _ticket(meter_id: str = "E-M-201", period: str = "2026-10",
            anomaly_type: str = "deviation_high") -> Ticket:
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
        anomaly_type=anomaly_type,
        hypothesis=("疑似夜间空调启停变化",),
        next_checks=("查该楼层夜间空调启停记录",),
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
        reported_by="能源管理岗-张某",
        reported_at=datetime(2026, 11, 2, 9, 30, tzinfo=CN_TZ),
    )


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


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or json.dumps(payload or {}, ensure_ascii=False)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class ScriptedHttpClient:
    """脚本化桩客户端：按序返回响应或抛异常，记录每次调用。"""

    def __init__(self, responses: list):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.default = FakeResponse(500, {"error": "default"})

    def post(self, url, content=None, headers=None):
        self.calls.append({"url": url, "content": content, "headers": headers})
        item = self.responses.pop(0) if self.responses else self.default
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture()
def httpserver():
    server = HTTPServer(host="127.0.0.1", port=0)
    server.start()
    yield server
    server.stop()


def _recorded_server(httpserver: HTTPServer, status: int, payload: dict):
    """挂记录型 handler：返回 (recorded_list)。recorded 收集 werkzeug Request。"""
    from werkzeug import Response

    recorded: list = []

    def handler(request):
        recorded.append(request)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return Response(body, status=status, mimetype="application/json")

    expectation = httpserver.expect_request(method="POST", uri="/api/v1/work-orders")
    expectation.respond_with_handler(handler)
    return recorded


def _client(ledger, **kwargs) -> ItsMClient:
    kwargs.setdefault("token", TOKEN)
    kwargs.setdefault("max_retries", 3)
    kwargs.setdefault("retry_base_s", 0.001)
    kwargs.setdefault("sleep", lambda s: None)
    if "base_url" not in kwargs:
        kwargs["base_url"] = "http://itsm.invalid"
    return ItsMClient(ledger, **kwargs)


class TestIdempotencyKey:
    def test_key_is_recomputable_sha256(self):
        key = idempotency_key("E-M-201", "2026-10", "deviation_high")
        expected = hashlib.sha256("E-M-201|2026-10|deviation_high".encode("utf-8")).hexdigest()
        assert key == expected
        assert len(key) == 64 and key == key.lower()

    def test_different_anomaly_type_different_key(self):
        a = idempotency_key("E-M-201", "2026-10", "deviation_high")
        b = idempotency_key("E-M-201", "2026-10", "deviation_low")
        assert a != b


class TestRequestContract:
    """请求体字段与规范逐字段一致 + 头正确（pytest_httpserver 真实 HTTP）。"""

    def test_body_fields_and_headers(self, ledger, httpserver):
        recorded = _recorded_server(
            httpserver, 201, {"work_order_no": "WO-2026-0001", "status": "accepted"}
        )
        client = _client(ledger, base_url=f"http://127.0.0.1:{httpserver.port}")
        result = client.dispatch(_ticket())

        assert result.receipt.work_order_no == "WO-2026-0001"
        assert result.idempotent_replay is False
        assert len(recorded) == 1

        req = recorded[0]
        assert req.method == "POST"
        assert req.path == "/api/v1/work-orders"
        body = json.loads(req.data.decode("utf-8"))
        # 字段集与 integration-spec.md §4 / spec.md 输出闭环逐字对齐
        expected_fields = {
            "title", "building_code", "dept_code", "meter_id", "period", "energy_type",
            "window_start", "window_end", "dev_ratio", "direction", "anomaly_type",
            "hypothesis", "next_checks", "evidence_rows", "detector_plan",
            "reported_by", "reported_at",
        }
        assert set(body.keys()) == expected_fields
        # evidence_rows 逐条含 ts/value/baseline/z/source_row
        assert set(body["evidence_rows"][0].keys()) == {"ts", "value", "baseline", "z", "source_row"}
        assert body["evidence_rows"][0]["source_row"] == 16
        # detector_plan 三项留痕
        assert set(body["detector_plan"].keys()) == {"detector_name", "contamination", "source"}
        # 认证头与幂等键头
        assert req.headers["Authorization"] == f"Bearer {TOKEN}"
        assert req.headers["Idempotency-Key"] == idempotency_key(
            "E-M-201", "2026-10", "deviation_high"
        )
        # 回执落库：可按 (meter_id, period) 反查完整派单记录
        receipts = ledger.query_receipts(meter_id="E-M-201", period="2026-10")
        assert len(receipts) == 1
        assert receipts[0].request_body  # 请求全文落库
        assert receipts[0].idempotency_key == idempotency_key("E-M-201", "2026-10", "deviation_high")


class TestIdempotentReplay:
    def test_local_replay_no_second_order(self, ledger, httpserver):
        """同键重投：本地已有回执 → 直接返回同一回执号，服务端只收到 1 次。"""
        recorded = _recorded_server(
            httpserver, 201, {"work_order_no": "WO-2026-0001", "status": "accepted"}
        )
        client = _client(ledger, base_url=f"http://127.0.0.1:{httpserver.port}")
        first = client.dispatch(_ticket())
        second = client.dispatch(_ticket())
        assert second.receipt.work_order_no == first.receipt.work_order_no
        assert second.idempotent_replay is True
        assert len(recorded) == 1  # 不产生第二张单

    def test_server_409_returns_same_receipt_no(self, ledger, httpserver):
        """服务端 409 幂等命中：按同一回执号处理。"""
        recorded = _recorded_server(
            httpserver, 409, {"work_order_no": "WO-EXISTING-9", "status": "idempotent_hit"}
        )
        client = _client(ledger, base_url=f"http://127.0.0.1:{httpserver.port}")
        result = client.dispatch(_ticket())
        assert result.receipt.work_order_no == "WO-EXISTING-9"
        assert result.idempotent_replay is True
        assert len(recorded) == 1
        # 409 命中也落库（同一回执号可反查）
        got = ledger.query_receipt_by_key(idempotency_key("E-M-201", "2026-10", "deviation_high"))
        assert got is not None and got.work_order_no == "WO-EXISTING-9"

    def test_409_without_receipt_no_raises(self, ledger, httpserver):
        _recorded_server(httpserver, 409, {"error": "conflict"})
        client = _client(ledger, base_url=f"http://127.0.0.1:{httpserver.port}")
        with pytest.raises(ItsmError):
            client.dispatch(_ticket())


class TestErrorSemantics:
    def test_422_field_invalid_no_retry(self, ledger, httpserver):
        """422 字段不合规：显式报错并指出不合格字段，不重试。"""
        recorded = _recorded_server(
            httpserver, 422, {"invalid_fields": ["hypothesis", "evidence_rows"]}
        )
        client = _client(ledger, base_url=f"http://127.0.0.1:{httpserver.port}")
        with pytest.raises(ItsmFieldInvalid) as exc_info:
            client.dispatch(_ticket())
        assert "hypothesis" in str(exc_info.value)
        assert exc_info.value.error_code == "ITSM_FIELD_INVALID"
        assert len(recorded) == 1  # 不重试

    def test_401_no_retry_no_token_leak(self, ledger, httpserver):
        recorded = _recorded_server(httpserver, 401, {"error": "unauthorized"})
        client = _client(ledger, base_url=f"http://127.0.0.1:{httpserver.port}")
        with pytest.raises(ItsmError) as exc_info:
            client.dispatch(_ticket())
        assert len(recorded) == 1
        assert TOKEN not in str(exc_info.value)  # 错误不回显凭据

    def test_5xx_retry_exhausted_then_pending_queue(self, ledger):
        """5xx：指数退避重投 max_retries 次，耗尽进待发队列。"""
        client_http = ScriptedHttpClient([FakeResponse(500, {"error": "boom"})] * 10)
        client = _client(ledger, http_client=client_http)
        with pytest.raises(ItsmRetryExhausted) as exc_info:
            client.dispatch(_ticket())
        assert len(client_http.calls) == 4  # 1 + 3 次重试
        assert "待发队列" in str(exc_info.value)
        pending = client.list_pending()
        assert len(pending) == 1
        assert pending[0]["last_error"] == "HTTP_500"
        assert pending[0]["idempotency_key"] == idempotency_key("E-M-201", "2026-10", "deviation_high")
        # 审计留痕（dispatch_pending）
        audits = ledger.query_audit(meter_id="E-M-201", period="2026-10", action="dispatch_pending")
        assert len(audits) == 1

    def test_timeout_retry_exhausted(self, ledger):
        """超时：按指数退避重试，耗尽进待发队列。"""
        client_http = ScriptedHttpClient([httpx.TimeoutException("timeout")] * 10)
        client = _client(ledger, http_client=client_http)
        with pytest.raises(ItsmRetryExhausted):
            client.dispatch(_ticket())
        assert len(client_http.calls) == 4
        assert len(client.list_pending()) == 1

    def test_missing_token_raises_without_value(self, ledger, monkeypatch):
        monkeypatch.delenv("ITSM_TOKEN", raising=False)
        client = ItsMClient(ledger, base_url="http://itsm.invalid", token="",
                            sleep=lambda s: None)
        with pytest.raises(ItsmError) as exc_info:
            client.dispatch(_ticket())
        assert "ITSM_TOKEN" in str(exc_info.value)

    def test_missing_base_url_raises(self, ledger, monkeypatch):
        monkeypatch.delenv("ITSM_BASE_URL", raising=False)
        client = ItsMClient(ledger, base_url="", token=TOKEN, sleep=lambda s: None)
        with pytest.raises(ItsmError) as exc_info:
            client.dispatch(_ticket())
        assert "itsm_base_url" in str(exc_info.value) or "ITSM_BASE_URL" in str(exc_info.value)


class TestPendingQueueResend:
    def test_resend_after_retry_exhausted(self, ledger):
        """重试耗尽 → 待发队列 → 服务端恢复后手动重发成功并清队列。"""
        responses = [FakeResponse(503, {"error": "down"})] * 4 + [
            FakeResponse(201, {"work_order_no": "WO-2026-0002", "status": "accepted"})
        ]
        client_http = ScriptedHttpClient(responses)
        client = _client(ledger, http_client=client_http)
        with pytest.raises(ItsmRetryExhausted):
            client.dispatch(_ticket())
        pending = client.list_pending()
        assert len(pending) == 1
        result = client.resend_pending(pending[0]["id"])
        assert result.receipt.work_order_no == "WO-2026-0002"
        assert client.list_pending() == []  # 重发成功移出队列
        # 回执落库可反查
        assert len(ledger.query_receipts(meter_id="E-M-201", period="2026-10")) == 1

    def test_resend_unknown_id_raises(self, ledger):
        client = _client(ledger)
        with pytest.raises(ItsmError):
            client.resend_pending(9999)


class TestConfirmGateIntegration:
    """确认闸门内置拦截：未确认零外发（客户端层，不依赖调用方自觉）。"""

    def test_unconfirmed_dispatch_blocked_zero_calls(self, ledger, httpserver):
        recorded = _recorded_server(httpserver, 201, {"work_order_no": "WO-1"})
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        client = _client(ledger, base_url=f"http://127.0.0.1:{httpserver.port}", gate=gate)
        with pytest.raises(ConfirmGateError):
            client.dispatch(_ticket())
        assert len(recorded) == 0  # 零外发

    def test_confirmed_dispatch_allowed(self, ledger, httpserver):
        recorded = _recorded_server(httpserver, 201, {"work_order_no": "WO-1"})
        ledger.save_verdict(_verdict())
        gate = ConfirmationGate(ledger)
        gate.confirm("E-M-201", "2026-10", "张某")
        client = _client(ledger, base_url=f"http://127.0.0.1:{httpserver.port}", gate=gate)
        result = client.dispatch(_ticket())
        assert result.receipt.work_order_no == "WO-1"
        assert len(recorded) == 1