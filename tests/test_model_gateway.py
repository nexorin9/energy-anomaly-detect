"""Task 9（id 9）验收：单一 OpenAI-compatible ModelGateway。

用 pytest_httpserver 协议替身断言（不连真实端点）：

* 请求体含 ``model`` / ``messages`` / ``temperature``，``complete_json``
  时另含 ``response_format={"type": "json_object"}``；
* ``Authorization: Bearer`` 头正确；
* 超时按约定重试后抛 ``ModelUnavailable``；4xx 不重试（替身只收到 1 次
  请求）；5xx 重试后抛错；退避间隔按 ``0.5s × 2^n`` 约定；
* ``complete_json`` 成功 / 校验失败（``SchemaValidationError``，不猜测填充）；
* 调用元数据落库（model / base_url_host / latency_ms / prompt_sha256 /
  response_sha256 / schema_ok / error_code / fallback_used）且**库里没有
  prompt 原文**；
* 配置默认从环境变量读（``MODEL_*``），缺失显式抛 ``ConfigError``。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest
from pytest_httpserver import HTTPServer
from werkzeug import Response

from energy_detect import ledger as led
from energy_detect.config import ConfigError
from energy_detect.gateway.model_gateway import (
    ModelError,
    ModelGateway,
    ModelGatewayError,
    ModelUnavailable,
    SchemaValidationError,
    validate_against_schema,
)

PROMPT_MARKER = "机密提示词-9f3a-不得落库"
CHAT_PATH = "/v1/chat/completions"


def _chat_response(content: str) -> dict:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "test-model",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _gateway(httpserver: HTTPServer, ledger: led.Ledger | None = None, **kwargs) -> ModelGateway:
    params = dict(
        base_url=httpserver.url_for(""),
        api_key="test-token-abc",
        model="test-model",
        timeout_s=2.0,
        max_retries=0,
    )
    params.update(kwargs)
    return ModelGateway(**params, ledger=ledger)


def _dump_db(ledger: led.Ledger) -> str:
    """全库转储（用于断言没有业务明细明文）。"""
    conn = ledger.connect()
    chunks = []
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall():
        for row in conn.execute(f'SELECT * FROM "{name}"').fetchall():
            chunks.append(str(dict(row)))
    return "\n".join(chunks)


@pytest.fixture()
def ledger(tmp_path: Path) -> led.Ledger:
    lg = led.Ledger(tmp_path / "ledger.sqlite3")
    lg.connect()
    lg.migrate()
    return lg


# --------------------------------------------------------------------------
# 协议形状
# --------------------------------------------------------------------------


class TestRequestShape:
    def test_complete_success_and_headers(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json(_chat_response("好的"))
        with _gateway(httpserver, ledger) as gateway:
            assert gateway.complete(PROMPT_MARKER) == "好的"

        assert len(httpserver.log) == 1
        request, _response = httpserver.log[0]
        body = request.get_json()
        assert body["model"] == "test-model"
        assert body["messages"] == [{"role": "user", "content": PROMPT_MARKER}]
        assert "temperature" in body
        assert "response_format" not in body  # complete 不带 response_format
        assert request.headers["Authorization"] == "Bearer test-token-abc"
        assert request.headers["Content-Type"] == "application/json"

    def test_complete_json_sends_response_format(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json(
            _chat_response(json.dumps({"detector_name": "IForest", "contamination": 0.1}))
        )
        schema = {
            "required": ["detector_name", "contamination"],
            "properties": {"detector_name": "str", "contamination": "float"},
        }
        with _gateway(httpserver, ledger) as gateway:
            plan = gateway.complete_json(PROMPT_MARKER, schema)
        assert plan == {"detector_name": "IForest", "contamination": 0.1}

        body = httpserver.log[0][0].get_json()
        assert body["response_format"] == {"type": "json_object"}


# --------------------------------------------------------------------------
# 超时 / 4xx / 5xx 语义
# --------------------------------------------------------------------------


class TestErrorSemantics:
    def test_timeout_raises_model_unavailable(self, httpserver: HTTPServer, ledger):
        def slow_handler(request):
            time.sleep(0.3)  # 超过客户端 timeout_s
            return Response(
                json.dumps(_chat_response("late")),
                status=200,
                content_type="application/json",
            )

        httpserver.expect_request(CHAT_PATH).respond_with_handler(slow_handler)
        with _gateway(httpserver, ledger, timeout_s=0.05, max_retries=0) as gateway:
            with pytest.raises(ModelUnavailable):
                gateway.complete(PROMPT_MARKER)

        time.sleep(0.35)  # 等替身 handler 跑完再计数（客户端已先超时放弃）
        assert len(httpserver.log) == 1  # 不重试
        rows = ledger.connect().execute("SELECT * FROM model_call").fetchall()
        assert rows[0]["error_code"] == "TIMEOUT"

    def test_4xx_raises_immediately_without_retry(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json({"error": "unauthorized"}, status=401)
        with _gateway(httpserver, ledger, max_retries=3, retry_base_s=0.001) as gateway:
            with pytest.raises(ModelError):
                gateway.complete(PROMPT_MARKER)

        assert len(httpserver.log) == 1  # 4xx 不重试：替身只收到 1 次请求
        rows = ledger.connect().execute("SELECT * FROM model_call").fetchall()
        assert rows[0]["error_code"] == "HTTP_401"

    def test_5xx_retries_then_raises(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json({"error": "boom"}, status=500)
        with _gateway(httpserver, ledger, max_retries=2, retry_base_s=0.001) as gateway:
            with pytest.raises(ModelUnavailable):
                gateway.complete(PROMPT_MARKER)

        assert len(httpserver.log) == 3  # 1 次初始 + 2 次重试
        rows = ledger.connect().execute("SELECT * FROM model_call").fetchall()
        assert len(rows) == 1  # 每次调用（含失败）落一条
        assert rows[0]["error_code"] == "HTTP_500"

    def test_backoff_schedule_is_exponential(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json({"error": "boom"}, status=503)
        delays: list[float] = []
        with _gateway(
            httpserver, ledger, max_retries=3, retry_base_s=0.5, sleep=delays.append
        ) as gateway:
            with pytest.raises(ModelUnavailable):
                gateway.complete(PROMPT_MARKER)

        assert delays == [0.5, 1.0, 2.0]  # 0.5s × 2^n
        assert len(httpserver.log) == 4

    def test_connection_error_retries_then_unavailable(self, httpserver: HTTPServer, ledger):
        # 不可解析的主机名 → 连接失败（非超时类网络错误），也走重试纪律
        delays: list[float] = []
        with _gateway(
            httpserver, ledger,
            base_url="http://no-such-host-for-test.invalid",
            max_retries=1, retry_base_s=0.001, sleep=delays.append,
        ) as gateway:
            with pytest.raises(ModelUnavailable):
                gateway.complete(PROMPT_MARKER)
        assert delays == [0.001]  # 重试了 1 次（max_retries=1）
        rows = ledger.connect().execute("SELECT * FROM model_call").fetchall()
        assert len(rows) == 1
        assert rows[0]["error_code"] == "CONNECTION_ERROR"


# --------------------------------------------------------------------------
# complete_json 校验
# --------------------------------------------------------------------------


class TestSchemaValidation:
    def test_missing_required_key_raises_explicit(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json(
            _chat_response(json.dumps({"contamination": 0.1}))  # 缺 detector_name
        )
        schema = {
            "required": ["detector_name", "contamination"],
            "properties": {"detector_name": "str", "contamination": "float"},
        }
        with _gateway(httpserver, ledger) as gateway:
            with pytest.raises(SchemaValidationError) as exc_info:
                gateway.complete_json(PROMPT_MARKER, schema)
        assert "detector_name" in str(exc_info.value)

        rows = ledger.connect().execute("SELECT * FROM model_call").fetchall()
        assert rows[0]["schema_ok"] == 0
        assert rows[0]["error_code"] == "SCHEMA_INVALID"

    def test_type_mismatch_raises(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json(
            _chat_response(json.dumps({"detector_name": 123, "contamination": "x"}))
        )
        schema = {
            "required": ["detector_name", "contamination"],
            "properties": {"detector_name": "str", "contamination": "float"},
        }
        with _gateway(httpserver, ledger) as gateway:
            with pytest.raises(SchemaValidationError) as exc_info:
                gateway.complete_json(PROMPT_MARKER, schema)
        assert "detector_name" in str(exc_info.value)

    def test_non_json_content_raises_schema_error(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json(_chat_response("这不是 JSON"))
        with _gateway(httpserver, ledger) as gateway:
            with pytest.raises(SchemaValidationError):
                gateway.complete_json(PROMPT_MARKER, {"required": [], "properties": {}})

    @pytest.mark.parametrize(
        ("payload", "type_name", "ok"),
        [
            ({"a": "x"}, "str", True),
            ({"a": 1}, "int", True),
            ({"a": 1.5}, "int", False),
            ({"a": True}, "int", False),
            ({"a": 1}, "float", True),
            ({"a": 1.5}, "float", True),
            ({"a": True}, "bool", True),
            ({"a": 1}, "bool", False),
            ({"a": [1]}, "list", True),
            ({"a": {"k": 1}}, "dict", True),
            ({"a": {"k": 1}}, "object", True),
            ({"a": "x"}, "list", False),
        ],
    )
    def test_validator_type_matrix(self, payload, type_name, ok):
        schema = {"required": list(payload), "properties": {"a": type_name}}
        if ok:
            assert validate_against_schema(payload, schema) == payload
        else:
            with pytest.raises(SchemaValidationError):
                validate_against_schema(payload, schema)

    def test_validator_rejects_unknown_type_name(self):
        with pytest.raises(SchemaValidationError):
            validate_against_schema({"a": 1}, {"properties": {"a": "number"}})


# --------------------------------------------------------------------------
# 可审计调用元数据（不落业务明细全文）
# --------------------------------------------------------------------------


class TestAuditMetadata:
    def test_call_metadata_recorded_without_plaintext(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json(
            _chat_response(json.dumps({"detector_name": "IForest", "contamination": 0.1}))
        )
        schema = {
            "required": ["detector_name"],
            "properties": {"detector_name": "str"},
        }
        with _gateway(httpserver, ledger) as gateway:
            gateway.complete_json(PROMPT_MARKER, schema)

        rows = ledger.connect().execute("SELECT * FROM model_call").fetchall()
        assert len(rows) == 1
        row = dict(rows[0])
        assert row["model"] == "test-model"
        assert row["base_url_host"] == urlparse(httpserver.url_for("")).netloc
        assert row["latency_ms"] is not None and row["latency_ms"] >= 0
        assert row["prompt_sha256"] == hashlib.sha256(PROMPT_MARKER.encode("utf-8")).hexdigest()
        assert row["schema_ok"] == 1
        assert row["error_code"] == ""
        assert row["fallback_used"] == 0
        assert len(row["response_sha256"]) == 64

        # 库里没有 prompt 原文与响应原文，只有 sha256 摘要
        dump = _dump_db(ledger)
        assert PROMPT_MARKER not in dump
        assert "detector_name" not in dump  # 响应全文也不落库

    def test_failed_call_still_recorded(self, httpserver: HTTPServer, ledger):
        httpserver.expect_request(CHAT_PATH).respond_with_json({"error": "bad"}, status=400)
        with _gateway(httpserver, ledger, max_retries=0) as gateway:
            with pytest.raises(ModelError):
                gateway.complete(PROMPT_MARKER)
        rows = ledger.connect().execute("SELECT * FROM model_call").fetchall()
        assert len(rows) == 1
        assert rows[0]["error_code"] == "HTTP_400"
        assert rows[0]["response_sha256"] == ""
        assert rows[0]["schema_ok"] is None


# --------------------------------------------------------------------------
# 配置来源
# --------------------------------------------------------------------------


class TestConfigSource:
    def test_defaults_come_from_env(self, httpserver: HTTPServer, monkeypatch):
        monkeypatch.setenv("MODEL_BASE_URL", httpserver.url_for(""))
        monkeypatch.setenv("MODEL_API_KEY", "env-token")
        monkeypatch.setenv("MODEL_MODEL", "env-model")
        monkeypatch.setenv("MODEL_TIMEOUT_S", "3")
        monkeypatch.setenv("MODEL_MAX_RETRIES", "1")
        httpserver.expect_request(CHAT_PATH).respond_with_json(_chat_response("env-ok"))
        with ModelGateway() as gateway:
            assert gateway.model == "env-model"
            assert gateway.timeout_s == 3.0
            assert gateway.max_retries == 1
            assert gateway.complete("hi") == "env-ok"
        assert httpserver.log[0][0].headers["Authorization"] == "Bearer env-token"

    def test_missing_env_raises_config_error_naming_vars(self, monkeypatch):
        for name in ("MODEL_BASE_URL", "MODEL_API_KEY", "MODEL_MODEL", "MODEL_TIMEOUT_S", "MODEL_MAX_RETRIES"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(ConfigError) as exc_info:
            ModelGateway()
        assert "MODEL_BASE_URL" in str(exc_info.value)

    def test_empty_api_key_rejected(self, httpserver: HTTPServer):
        with pytest.raises(ModelGatewayError):
            _gateway(httpserver, api_key="  ")
