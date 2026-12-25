"""单一 OpenAI-compatible 模型网关（id 9）。

``ai_role=core``：院内端点、本地模型、公有云共用同一配置面，只选
OpenAI-compatible 一种协议，业务层不得耦合厂商 SDK。

对外只暴露两个业务方法（照源产品 ``plan_detection`` 的
``llm_client=(prompt:str)->str`` 形参形状接入选型与归因两处调用点）：

* ``complete(prompt) -> str`` —— 纯文本补全；
* ``complete_json(prompt, schema) -> dict`` —— 结构化补全，
  ``response_format={"type": "json_object"}``，响应 content 解析为 JSON 后
  按 schema 做**最小校验**（required 键存在 + 类型匹配），校验失败抛
  :class:`SchemaValidationError`，显式报错而不猜测填充。

协议：``POST {base_url}/v1/chat/completions``，Header
``Authorization: Bearer {api_key}`` / ``Content-Type: application/json``，
body 含 ``model`` / ``messages`` / ``temperature``（``complete_json`` 时
另含 ``response_format``）。出站用 ``httpx.Client`` 真实调用；测试层用
本地协议替身（pytest_httpserver），不连真实端点。

超时与错误语义：

* timeout / 连接失败 / 5xx → 指数退避重试（``retry_base_s × 2^n``，默认
  0.5s 起），``max_retries`` 次后仍失败抛 :class:`ModelUnavailable`；
* 4xx → 立即抛 :class:`ModelError`，**不重试**；
* 响应结构不合法（非 JSON / 缺 ``choices[0].message.content``）→
  :class:`ModelError`。

可审计调用元数据：每次调用（含失败）经 ``ledger.record_model_call`` 落库
``model / base_url_host / latency_ms / prompt_sha256 / response_sha256 /
schema_ok / error_code / fallback_used``；**不落业务明细全文**——库里只有
prompt 与响应的 sha256 摘要。``ledger`` 可注入（缺省不落库；生产由装配层
注入用户数据目录的真 SQLite）。

配置：``MODEL_BASE_URL`` / ``MODEL_API_KEY`` / ``MODEL_MODEL`` /
``MODEL_TIMEOUT_S`` / ``MODEL_MAX_RETRIES`` 全部从环境变量读
（``config.load_model_settings``）；构造参数可显式注入覆盖（测试用）。
"""

from __future__ import annotations

import hashlib
import json
import time as _time
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from ..config import ModelSettings, load_model_settings
from ..ledger import Ledger

# --------------------------------------------------------------------------
# 错误语义（带稳定错误码，供 observability 错误码表统一）
# --------------------------------------------------------------------------


class ModelGatewayError(RuntimeError):
    """模型网关错误基类。"""

    error_code = "MODEL_GATEWAY_ERROR"


class ModelError(ModelGatewayError):
    """4xx / 协议级错误：立即失败，不重试（凭据或请求体问题，重试无意义）。"""

    error_code = "MODEL_HTTP_ERROR"


class ModelUnavailable(ModelGatewayError):
    """超时 / 连接失败 / 5xx：重试耗尽后仍不可用。"""

    error_code = "MODEL_UNAVAILABLE"


class SchemaValidationError(ModelGatewayError):
    """``complete_json`` 响应与 schema 不符：显式报错，不猜测填充。"""

    error_code = "MODEL_SCHEMA_INVALID"


# --------------------------------------------------------------------------
# 最小 schema 校验器（不引 jsonschema 包）
# --------------------------------------------------------------------------

#: 支持的类型枚举
SCHEMA_TYPES: tuple[str, ...] = ("str", "int", "float", "bool", "list", "dict", "object")

_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "str": lambda v: isinstance(v, str),
    "int": lambda v: isinstance(v, int) and not isinstance(v, bool),
    # JSON 数字不区分整型与浮点型：int 值满足 float 期望
    "float": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "bool": lambda v: isinstance(v, bool),
    "list": lambda v: isinstance(v, list),
    "dict": lambda v: isinstance(v, dict),
    "object": lambda v: isinstance(v, dict),
}


def validate_against_schema(payload: Any, schema: dict[str, Any]) -> dict[str, Any]:
    """按 schema 做最小校验：顶层必须是 object；required 键存在；类型匹配。

    schema 契约::

        {
          "required": ["detector_name", "contamination"],
          "properties": {"detector_name": "str", "contamination": "float"},
        }

    ``properties`` 值可为类型名字符串，或 ``{"type": "..."}`` 形式。
    校验失败抛 :class:`SchemaValidationError` 并点名问题字段；**不做任何
    猜测填充或默认值补齐**。
    """
    if not isinstance(schema, dict):
        raise SchemaValidationError(
            f"schema 必须是 dict，实为 {type(schema).__name__}"
        )
    if not isinstance(payload, dict):
        raise SchemaValidationError(
            f"响应顶层必须是 JSON object，实为 {type(payload).__name__}"
        )

    required = schema.get("required") or []
    missing = [str(key) for key in required if key not in payload]
    if missing:
        raise SchemaValidationError("响应缺少必需键：" + "、".join(missing))

    properties = schema.get("properties") or {}
    for key, expected in properties.items():
        if key not in payload:
            continue
        type_name = expected.get("type") if isinstance(expected, dict) else expected
        if not isinstance(type_name, str) or type_name not in _TYPE_CHECKS:
            raise SchemaValidationError(
                f"字段 {key!r} 的 schema 类型非法：{type_name!r}"
                f"（支持 {'、'.join(SCHEMA_TYPES)}）"
            )
        if not _TYPE_CHECKS[type_name](payload[key]):
            actual = type(payload[key]).__name__
            raise SchemaValidationError(
                f"字段 {key!r} 类型不匹配：期望 {type_name}，实为 {actual}"
            )
    return payload


# --------------------------------------------------------------------------
# 网关
# --------------------------------------------------------------------------


class ModelGateway:
    """单一 OpenAI-compatible 网关。

    用法::

        with ModelGateway(ledger=ledger) as gateway:   # 配置全从环境变量读
            text = gateway.complete("...")
            plan = gateway.complete_json("...", {"required": [...], "properties": {...}})

    构造参数 ``base_url`` / ``api_key`` / ``model`` / ``timeout_s`` /
    ``max_retries`` 任一为 ``None`` 时整体回退 ``load_model_settings()``
    读环境变量（缺失仍显式抛 ``ConfigError`` 并点名变量）。
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout_s: float | None = None,
        max_retries: int | None = None,
        *,
        ledger: Ledger | None = None,
        temperature: float = 0.1,
        retry_base_s: float = 0.5,
        sleep: Callable[[float], None] = _time.sleep,
    ) -> None:
        if any(v is None for v in (base_url, api_key, model, timeout_s, max_retries)):
            settings: ModelSettings = load_model_settings()
            base_url = settings.base_url if base_url is None else base_url
            api_key = settings.api_key if api_key is None else api_key
            model = settings.model if model is None else model
            timeout_s = settings.timeout_s if timeout_s is None else timeout_s
            max_retries = settings.max_retries if max_retries is None else max_retries

        if not str(base_url).startswith(("http://", "https://")):
            raise ModelGatewayError(
                f"MODEL_BASE_URL 必须是 http(s) 地址，实为 {base_url!r}"
            )
        if not str(api_key).strip():
            raise ModelGatewayError("MODEL_API_KEY 不能为空（凭据一律从环境变量读取）")
        if float(timeout_s) <= 0:
            raise ModelGatewayError(f"MODEL_TIMEOUT_S 必须为正数，实为 {timeout_s}")
        if int(max_retries) < 0:
            raise ModelGatewayError(f"MODEL_MAX_RETRIES 不能为负数，实为 {max_retries}")
        if retry_base_s <= 0:
            raise ModelGatewayError(f"retry_base_s 必须为正数，实为 {retry_base_s}")

        self.base_url = str(base_url).rstrip("/")
        self.api_key = str(api_key).strip()
        self.model = str(model)
        self.timeout_s = float(timeout_s)
        self.max_retries = int(max_retries)
        self.temperature = float(temperature)
        self.retry_base_s = float(retry_base_s)
        self._sleep = sleep
        self._ledger = ledger
        self.endpoint = self.base_url + "/v1/chat/completions"
        self.base_url_host = urlparse(self.base_url).netloc or self.base_url
        self._client = httpx.Client(timeout=httpx.Timeout(self.timeout_s))

    # ------------------------------------------------------------------ 生命周期

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ModelGateway":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ 业务方法

    def complete(self, prompt: str, *, purpose: str = "complete") -> str:
        """纯文本补全：``(prompt: str) -> str``，可直接作 ``llm_client`` 注入。"""
        return self._call(prompt, json_mode=False, schema=None, purpose=purpose)

    def complete_json(
        self, prompt: str, schema: dict[str, Any], *, purpose: str = "complete_json"
    ) -> dict[str, Any]:
        """结构化补全：``response_format=json_object`` + 最小 schema 校验。

        校验失败抛 :class:`SchemaValidationError`（显式错误，不猜测填充）。
        """
        return self._call(prompt, json_mode=True, schema=schema, purpose=purpose)

    # ------------------------------------------------------------------ 内部实现

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def _body(self, prompt: str, json_mode: bool) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self.temperature,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        return body

    def _backoff_delay(self, attempt: int) -> float:
        """第 ``attempt`` 次重试（0 起）前的等待：``retry_base_s × 2^attempt``。"""
        return self.retry_base_s * (2**attempt)

    def _call(
        self,
        prompt: str,
        *,
        json_mode: bool,
        schema: dict[str, Any] | None,
        purpose: str,
    ) -> Any:
        body = self._body(prompt, json_mode)
        prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        start = _time.monotonic()

        state = {
            "response_sha256": "",
            "schema_ok": None,  # None=不适用或未到达内容阶段；True/False=校验结果
            "error_code": "",
        }
        try:
            data = self._request_with_retries(body, state)
            content = self._extract_content(data, state)
            response_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
            state["response_sha256"] = response_sha256

            if not json_mode:
                return content

            try:
                payload = json.loads(content)
            except ValueError as exc:
                state["schema_ok"] = False
                state["error_code"] = "SCHEMA_INVALID"
                raise SchemaValidationError(
                    f"响应 content 不是合法 JSON：{exc}"
                ) from exc

            if schema is not None:
                try:
                    payload = validate_against_schema(payload, schema)
                except SchemaValidationError:
                    state["schema_ok"] = False
                    state["error_code"] = "SCHEMA_INVALID"
                    raise
            state["schema_ok"] = True
            return payload
        finally:
            latency_ms = int((_time.monotonic() - start) * 1000)
            self._record(purpose, latency_ms, prompt_sha256, state)

    def _request_with_retries(self, body: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """发送请求并执行重试纪律；终态错误抛 ModelError / ModelUnavailable。"""
        attempt = 0
        while True:
            try:
                response = self._client.post(self.endpoint, json=body, headers=self._headers())
            except httpx.TimeoutException as exc:
                state["error_code"] = "TIMEOUT"
                if attempt >= self.max_retries:
                    raise ModelUnavailable(
                        f"模型服务超时（已重试 {attempt} 次仍不可用）：{exc}"
                    ) from exc
                self._sleep(self._backoff_delay(attempt))
                attempt += 1
                continue
            except httpx.HTTPError as exc:
                state["error_code"] = "CONNECTION_ERROR"
                if attempt >= self.max_retries:
                    raise ModelUnavailable(
                        f"模型服务连接失败（已重试 {attempt} 次仍不可用）：{exc}"
                    ) from exc
                self._sleep(self._backoff_delay(attempt))
                attempt += 1
                continue

            if response.status_code >= 500:
                state["error_code"] = f"HTTP_{response.status_code}"
                if attempt >= self.max_retries:
                    raise ModelUnavailable(
                        f"模型服务返回 {response.status_code}（已重试 {attempt} 次仍不可用）"
                    )
                self._sleep(self._backoff_delay(attempt))
                attempt += 1
                continue
            if 400 <= response.status_code < 500:
                # 4xx 立即抛错，不重试：凭据 / 请求体问题，重试只会重复失败
                state["error_code"] = f"HTTP_{response.status_code}"
                raise ModelError(
                    f"模型服务返回 {response.status_code}（4xx 不重试）："
                    f"请检查 MODEL_API_KEY 凭据与请求内容"
                )
            if response.status_code >= 300:
                state["error_code"] = f"HTTP_{response.status_code}"
                raise ModelError(f"模型服务返回非 2xx 状态：{response.status_code}")

            try:
                data = response.json()
            except ValueError as exc:
                state["error_code"] = "BAD_RESPONSE"
                raise ModelError("模型服务响应不是合法 JSON") from exc
            if not isinstance(data, dict):
                state["error_code"] = "BAD_RESPONSE"
                raise ModelError(
                    f"模型服务响应顶层必须是 JSON object，实为 {type(data).__name__}"
                )
            return data

    @staticmethod
    def _extract_content(data: dict[str, Any], state: dict[str, Any]) -> str:
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            state["error_code"] = "BAD_RESPONSE"
            raise ModelError(
                "模型服务响应缺少 choices[0].message.content"
            ) from exc
        if not isinstance(content, str):
            state["error_code"] = "BAD_RESPONSE"
            raise ModelError(
                f"响应 content 必须是字符串，实为 {type(content).__name__}"
            )
        return content

    def _record(
        self, purpose: str, latency_ms: int, prompt_sha256: str, state: dict[str, Any]
    ) -> None:
        """落可审计调用元数据（含失败）；不落业务明细全文。"""
        if self._ledger is None:
            return
        self._ledger.record_model_call(
            purpose=purpose or "chat",
            model=self.model,
            base_url_host=self.base_url_host,
            latency_ms=latency_ms,
            prompt_sha256=prompt_sha256,
            response_sha256=state["response_sha256"],
            schema_ok=state["schema_ok"],
            error_code=state["error_code"],
            fallback_used=False,
        )


__all__ = [
    "SCHEMA_TYPES",
    "ModelError",
    "ModelGateway",
    "ModelGatewayError",
    "ModelUnavailable",
    "SchemaValidationError",
    "validate_against_schema",
]
