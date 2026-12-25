"""Task 40 验收：真实外发链路。

从「常态→待核查→人工确认」到写回成功，断言：
- 外发请求体字段与 spec.md 规范逐字段一致、响应回执号落库；
- 重复投递不产生第二张单（本地幂等 + 服务端 409 同回执号）；
- 出站客户端凭据全部来自环境变量；
- 源码中无硬编码凭据（扫描项目子目录 token 与密码字面量）；
- docs/integration-spec.md 写明真实协议、字段规范、错误码语义、凭据位，
  以及本地替身仅用于测试层。

测试用 pytest_httpserver 本地协议替身（替身只出现在测试数据层，
不改变产品代码的协议形态）。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import pytest
from pytest_httpserver import HTTPServer

from energy_detect.closure.confirm import ConfirmGateError, ConfirmationGate
from energy_detect.closure.itsm_client import ItsMClient, idempotency_key
from energy_detect.ledger import Ledger
from energy_detect.models import CN_TZ, EvidenceRow, Verdict
from energy_detect.verdict.ticket import generate_ticket

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"

#: spec.md「输出闭环」body 字段（逐字对齐目标）
SPEC_BODY_FIELDS = {
    "title", "building_code", "dept_code", "meter_id", "period", "energy_type",
    "window_start", "window_end", "dev_ratio", "direction", "anomaly_type",
    "hypothesis", "next_checks", "evidence_rows", "detector_plan",
    "reported_by", "reported_at",
}

TOKEN = "env-injected-test-token"


@pytest.fixture()
def ledger(tmp_path):
    led = Ledger(tmp_path / "e2e.sqlite3")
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
            EvidenceRow(datetime(2026, 9, 30, 8, 0, tzinfo=CN_TZ), 5100.0, 5100.0, -0.2, 14),
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        outcome="anomaly", shape="step",
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
    )


def _ticket(verdict: Verdict):
    return generate_ticket(
        verdict,
        hypothesis=("疑似夜间空调启停变化",),
        next_checks=("查该楼层夜间空调启停记录",),
        reported_by="能源管理岗-张某",
    )


@pytest.fixture()
def httpserver():
    server = HTTPServer(host="127.0.0.1", port=0)
    server.start()
    yield server
    server.stop()


def _post_handler(httpserver, status: int, payload: dict):
    from werkzeug import Response

    recorded: list = []

    def handler(request):
        recorded.append(request)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return Response(body, status=status, mimetype="application/json")

    httpserver.expect_request(method="POST", uri="/api/v1/work-orders").respond_with_handler(handler)
    return recorded


class TestFullChainNormalToReceipt:
    def test_confirm_then_dispatch_receipt_landed(self, ledger, httpserver, monkeypatch):
        """常态→待核查→人工确认→写回成功：请求体逐字段一致、回执号落库。"""
        monkeypatch.setenv("ITSM_TOKEN", TOKEN)
        recorded = _post_handler(httpserver, 201, {"work_order_no": "WO-2026-0042", "status": "accepted"})

        # 1. 判定落库（内核产出异常候选 → 待核查）
        verdict = _verdict()
        ledger.save_verdict(verdict)
        assert ledger.query_verdict_state("E-M-201", "2026-10") == "pending_review"

        # 2. 人工确认闸门（确认前零外发）
        gate = ConfirmationGate(ledger)
        client = ItsMClient(ledger, base_url=f"http://127.0.0.1:{httpserver.port}", gate=gate)
        ticket = _ticket(verdict)
        with pytest.raises(ConfirmGateError):  # 未确认 → 拦截
            client.dispatch(ticket)
        assert len(recorded) == 0

        # 3. 确认 → 派单
        result = gate.confirm("E-M-201", "2026-10", "张某")
        assert result.state.value == "dispatched"
        dispatch = client.dispatch(ticket)
        assert dispatch.receipt.work_order_no == "WO-2026-0042"
        assert len(recorded) == 1

        # 4. 外发请求体字段与 spec.md 规范逐字段一致
        req = recorded[0]
        body = json.loads(req.data.decode("utf-8"))
        assert set(body.keys()) == SPEC_BODY_FIELDS
        assert set(body["evidence_rows"][0].keys()) == {"ts", "value", "baseline", "z", "source_row"}
        assert set(body["detector_plan"].keys()) == {"detector_name", "contamination", "source"}
        assert body["meter_id"] == "E-M-201"
        assert body["period"] == "2026-10"
        assert body["direction"] == "high"
        # 幂等键头可复算（anomaly_type 取核查单实际值）
        assert req.headers["Idempotency-Key"] == idempotency_key(
            "E-M-201", "2026-10", ticket.anomaly_type
        )
        # 凭据来自环境变量
        assert req.headers["Authorization"] == f"Bearer {TOKEN}"

        # 5. 响应回执号落库，可按 (meter_id, period) 反查完整派单记录
        receipts = ledger.query_receipts(meter_id="E-M-201", period="2026-10")
        assert len(receipts) == 1
        assert receipts[0].work_order_no == "WO-2026-0042"
        assert receipts[0].request_body  # 请求全文落库
        audits = ledger.query_audit(meter_id="E-M-201", period="2026-10", action="dispatch")
        assert audits


class TestDuplicateDispatch:
    def test_local_idempotent_no_second_order(self, ledger, httpserver):
        """同一 (meter_id, period, anomaly_type) 连投两次：只产生一张工单且同一回执号。"""
        recorded = _post_handler(httpserver, 201, {"work_order_no": "WO-2026-0043", "status": "accepted"})
        verdict = _verdict()
        ledger.save_verdict(verdict)
        gate = ConfirmationGate(ledger)
        gate.confirm("E-M-201", "2026-10", "张某")
        client = ItsMClient(ledger, base_url=f"http://127.0.0.1:{httpserver.port}",
                            token=TOKEN, gate=gate)
        ticket = _ticket(verdict)
        first = client.dispatch(ticket)
        second = client.dispatch(ticket)
        assert first.receipt.work_order_no == second.receipt.work_order_no == "WO-2026-0043"
        assert second.idempotent_replay is True
        assert len(recorded) == 1  # 服务端只收到一次
        assert len(ledger.query_receipts(meter_id="E-M-201", period="2026-10")) == 1

    def test_server_409_same_receipt_no(self, ledger, httpserver):
        """服务端 409 幂等命中：按同一回执号处理，不产生第二张单。"""
        recorded = _post_handler(httpserver, 409, {"work_order_no": "WO-EXISTING-9", "status": "idempotent_hit"})
        verdict = _verdict()
        ledger.save_verdict(verdict)
        gate = ConfirmationGate(ledger)
        gate.confirm("E-M-201", "2026-10", "张某")
        client = ItsMClient(ledger, base_url=f"http://127.0.0.1:{httpserver.port}",
                            token=TOKEN, gate=gate)
        result = client.dispatch(_ticket(verdict))
        assert result.receipt.work_order_no == "WO-EXISTING-9"
        assert result.idempotent_replay is True
        assert len(recorded) == 1


class TestNoHardcodedCredentials:
    #: 凭据样式赋值：变量名含 token/password/api_key/secret 且赋非空字面量
    _CRED_ASSIGN = re.compile(
        r"""(?ix)
        \b(\w*(?:token|password|passwd|api_key|apikey|secret)\w*)\s*=\s*
        ["']([^"']{6,})["']
        """
    )
    #: 占位/测试/环境变量读取样式（允许）
    _ALLOW = re.compile(r"(?i)(placeholder|example|your-|changeme|test-|dummy|not-real|xxx|<.*>|os\.environ|getenv|environ)")
    #: 非凭据变量名（设计令牌文件名/路径等）
    _NON_CRED_VAR = re.compile(r"(?i)(FILENAME|PATH|DIR|FORMAT|MODE|KEYBOARD)")
    #: 文件名样式值（.json/.css/.qss/.toml 等）
    _FILE_VALUE = re.compile(r"(?i)\.(json|css|qss|toml|ya?ml|txt|xml|ini)$")

    def test_src_has_no_hardcoded_credentials(self):
        offenders = []
        for py in SRC_DIR.rglob("*.py"):
            text = py.read_text(encoding="utf-8")
            for match in self._CRED_ASSIGN.finditer(text):
                var, value = match.group(1), match.group(2)
                if self._ALLOW.search(value):
                    continue
                if self._NON_CRED_VAR.search(var):
                    continue
                if self._FILE_VALUE.search(value):
                    continue
                offenders.append(f"{py.relative_to(PROJECT_ROOT)}: {var}={value[:20]!r}")
        assert not offenders, f"源码疑似硬编码凭据：{offenders}"

    def test_no_bearer_literal_in_src(self):
        """源码不得出现 Bearer + 字面量 token（凭据一律环境变量）。"""
        pattern = re.compile(r"""Bearer\s+["'][A-Za-z0-9_\-]{12,}["']""")
        offenders = []
        for py in SRC_DIR.rglob("*.py"):
            for match in pattern.finditer(py.read_text(encoding="utf-8")):
                offenders.append(f"{py.relative_to(PROJECT_ROOT)}: {match.group(0)[:30]}")
        assert not offenders, f"源码疑似硬编码 Bearer token：{offenders}"


class TestIntegrationSpecDocuments:
    def test_spec_covers_real_protocol_and_credential_slots(self):
        spec = (PROJECT_ROOT / "docs" / "integration-spec.md").read_text(encoding="utf-8")
        # 真实协议与字段规范
        assert "POST" in spec and "/api/v1/work-orders" in spec
        assert "Idempotency-Key" in spec
        assert "sha256(meter_id|period|anomaly_type)" in spec
        assert "Bearer" in spec
        # 错误码语义
        for code in ("409", "422", "5xx"):
            assert code in spec
        # 凭据位（环境变量）
        for env in ("ITSM_TOKEN", "ENERGY_METER_TOKEN", "ENERGY_DB_DSN", "MODEL_BASE_URL"):
            assert env in spec
        # 本地替身仅用于测试层的声明
        assert "替身" in spec and ("测试层" in spec or "仅测试" in spec or "测试" in spec)
        # 不得出现源 repo 名
        assert "pyod" not in spec.lower()