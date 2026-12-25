"""模型网关层（id 9 / id 25）。

* :mod:`~energy_detect.gateway.model_gateway` —— 单一 OpenAI-compatible
  ``ModelGateway``：只暴露 ``complete(prompt)->str`` 与
  ``complete_json(prompt, schema)->dict`` 两个业务方法（照源产品
  ``plan_detection(llm_client=...)`` 的 ``(prompt:str)->str`` 形参形状），
  业务层不得耦合厂商 SDK；
* :mod:`~energy_detect.gateway.fallback` —— 降级路径：选型回落规则路由
  （KB 默认序）+ 归因回落固定模板 + fallback 标记 + 不自动派单。
"""

from .fallback import (
    ATTRIBUTION_MODE_FALLBACK,
    MARKER_TEXT,
    ROUTING_MODE_FALLBACK,
    attribute_with_fallback,
    plan_with_fallback,
    rule_fallback_plan,
    template_attribution,
)
from .model_gateway import (
    ModelError,
    ModelGateway,
    ModelGatewayError,
    ModelUnavailable,
    SchemaValidationError,
    validate_against_schema,
)

__all__ = [
    "ATTRIBUTION_MODE_FALLBACK",
    "MARKER_TEXT",
    "ModelError",
    "ModelGateway",
    "ModelGatewayError",
    "ModelUnavailable",
    "ROUTING_MODE_FALLBACK",
    "SchemaValidationError",
    "attribute_with_fallback",
    "plan_with_fallback",
    "rule_fallback_plan",
    "template_attribution",
    "validate_against_schema",
]