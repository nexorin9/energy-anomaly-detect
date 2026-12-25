"""配置与凭据读取（Task 4）。

纪律（spec.md「部署与集成」）：

- **凭据一律从环境变量读**：``ENERGY_METER_TOKEN`` / ``ITSM_TOKEN`` /
  ``ENERGY_DB_DSN`` / ``ENERGY_DB_USER`` / ``ENERGY_DB_PASSWORD`` /
  ``MODEL_BASE_URL`` / ``MODEL_API_KEY`` / ``MODEL_MODEL`` /
  ``MODEL_TIMEOUT_S`` / ``MODEL_MAX_RETRIES``。
- **禁止硬编码**：本模块不内置任何默认凭据值；缺失时抛 :class:`ConfigError`
  并点名缺哪个变量，而不是静默用默认值。
- ``config.toml`` 只放**非密钥**配置：路径、阈值、调度计划、对端地址；
  ``.env.example`` 只给占位值。
- 状态存本地 SQLite，路径默认在**用户数据目录**（不落在项目子目录），
  可用 ``ENERGY_DETECT_DATA_DIR`` 覆盖。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # Python ≥ 3.11
    import tomllib
except ModuleNotFoundError:  # Python 3.10：tomli 是 tomllib 的官方回退包
    import tomli as tomllib

#: 凭据环境变量名（顺序即报错时的列出顺序）
CREDENTIAL_VARS: tuple[str, ...] = (
    "ENERGY_METER_TOKEN",
    "ITSM_TOKEN",
    "ENERGY_DB_DSN",
    "ENERGY_DB_USER",
    "ENERGY_DB_PASSWORD",
)

#: 模型网关环境变量名
MODEL_VARS: tuple[str, ...] = (
    "MODEL_BASE_URL",
    "MODEL_API_KEY",
    "MODEL_MODEL",
    "MODEL_TIMEOUT_S",
    "MODEL_MAX_RETRIES",
)


class ConfigError(RuntimeError):
    """配置错误（带稳定错误码，供 observability 错误码表统一）。"""

    error_code = "CONFIG_ERROR"


@dataclass(frozen=True)
class Credentials:
    """出站/入站凭据（全部来自环境变量，无默认值）。"""

    energy_meter_token: str
    itsm_token: str
    db_dsn: str
    db_user: str
    db_password: str


@dataclass(frozen=True)
class ModelSettings:
    """OpenAI-compatible 模型网关配置（全部来自环境变量）。"""

    base_url: str
    api_key: str
    model: str
    timeout_s: float
    max_retries: int


@dataclass(frozen=True)
class Thresholds:
    """判定阈值（config.toml [thresholds]；院内口径待动力科确认，经验推断）。"""

    deviation_ratio: float = 0.30
    min_history_periods: int = 6
    missing_rate_max: float = 0.30
    constant_run: int = 3
    zero_rate_max: float = 0.50
    step_ratio: float = 2.0


@dataclass(frozen=True)
class Schedule:
    """调度计划（config.toml [schedule]）。"""

    enabled: bool = True
    monthly_closing_day: int = 25


@dataclass(frozen=True)
class Integration:
    """对端地址与视图名（config.toml [integration]；非密钥，可被 env 覆盖）。"""

    energy_meter_base_url: str = ""
    itsm_base_url: str = ""
    meter_view: str = "v_energy_meter_reading"


@dataclass(frozen=True)
class Priority:
    """选型优先级轴与院内禁用检测器清单（config.toml [priority]；Task 24）。

    只追加、不改既有段：本 dataclass 与 [priority] 段由 id 8/24 选型层
    （engine/planning.py）消费；``exclude_detectors`` 为空清单时选型行为
    与不传任何排除完全一致。
    """

    #: 优先级档：few_false_positive（少误报）| few_false_negative（少漏报）|
    #: balanced（均衡）；合法性由 planning.plan_detection 对照 KB priority_axes 校验
    axis: str = "balanced"
    #: 院内禁用检测器清单：命中即从受限候选集剔除，计划里记 excluded 原因
    #: （'excluded_by_hospital_list'）
    exclude_detectors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Paths:
    """路径配置（config.toml [paths]；相对项落在用户数据目录下）。"""

    db_name: str = "energy_detect.sqlite3"
    inbox_dir: str = "meter-inbox"
    ledger_dir: str = "ledger-inbox"
    reports_dir: str = "reports"
    export_dir: str = "exports"
    logs_dir: str = "logs"


@dataclass(frozen=True)
class AppConfig:
    """非密钥配置全集。"""

    paths: Paths = field(default_factory=Paths)
    thresholds: Thresholds = field(default_factory=Thresholds)
    schedule: Schedule = field(default_factory=Schedule)
    integration: Integration = field(default_factory=Integration)
    priority: Priority = field(default_factory=Priority)


def user_data_dir() -> Path:
    """用户数据目录：Windows 用 %LOCALAPPDATA%，其余用 ~/.local/share。

    ``ENERGY_DETECT_DATA_DIR`` 可覆盖（测试与便携部署用）。
    """
    override = os.environ.get("ENERGY_DETECT_DATA_DIR", "").strip()
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip()
        if base:
            return Path(base) / "EnergyAnomalyDetect"
        return Path.home() / "AppData" / "Local" / "EnergyAnomalyDetect"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg:
        return Path(xdg) / "energy-anomaly-detect"
    return Path.home() / ".local" / "share" / "energy-anomaly-detect"


def _require_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value.strip():
        raise ConfigError(
            f"缺少环境变量 {name}：凭据与模型配置一律从环境变量读取，"
            f"请设置 {name} 后重试（占位模板见 .env.example）"
        )
    return value.strip()


def load_credentials(required: tuple[str, ...] = CREDENTIAL_VARS) -> Credentials:
    """读凭据；缺任何一个都抛 :class:`ConfigError` 并点名缺失变量。"""
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    if missing:
        raise ConfigError(
            "缺少凭据环境变量：" + "、".join(missing)
            + "。凭据一律从环境变量读取，禁止写入代码或 config.toml（模板见 .env.example）"
        )
    return Credentials(
        energy_meter_token=os.environ["ENERGY_METER_TOKEN"].strip(),
        itsm_token=os.environ["ITSM_TOKEN"].strip(),
        db_dsn=os.environ["ENERGY_DB_DSN"].strip(),
        db_user=os.environ["ENERGY_DB_USER"].strip(),
        db_password=os.environ["ENERGY_DB_PASSWORD"].strip(),
    )


def load_model_settings() -> ModelSettings:
    """读模型网关配置；缺失或非法都显式报错。"""
    base_url = _require_env("MODEL_BASE_URL")
    api_key = _require_env("MODEL_API_KEY")
    model = _require_env("MODEL_MODEL")
    timeout_raw = _require_env("MODEL_TIMEOUT_S")
    retries_raw = _require_env("MODEL_MAX_RETRIES")
    try:
        timeout_s = float(timeout_raw)
    except ValueError as exc:
        raise ConfigError(f"MODEL_TIMEOUT_S 必须为数字秒数，实为 {timeout_raw!r}") from exc
    if timeout_s <= 0:
        raise ConfigError(f"MODEL_TIMEOUT_S 必须为正数，实为 {timeout_s}")
    try:
        max_retries = int(retries_raw)
    except ValueError as exc:
        raise ConfigError(f"MODEL_MAX_RETRIES 必须为整数，实为 {retries_raw!r}") from exc
    if max_retries < 0:
        raise ConfigError(f"MODEL_MAX_RETRIES 不能为负数，实为 {max_retries}")
    return ModelSettings(
        base_url=base_url, api_key=api_key, model=model,
        timeout_s=timeout_s, max_retries=max_retries,
    )


def _section(data: dict[str, Any], name: str) -> dict[str, Any]:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"config.toml [{name}] 必须是表")
    return value


def load_app_config(toml_path: str | Path | None = None) -> AppConfig:
    """读 config.toml（非密钥配置）。文件不存在时用默认值。"""
    path = Path(toml_path) if toml_path else _default_config_path()
    if not path.exists():
        return AppConfig()
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"config.toml 解析失败（{path}）：{exc}") from exc

    _forbid_secrets(data, path)

    paths_raw = _section(data, "paths")
    paths = Paths(
        db_name=str(paths_raw.get("db_name", Paths.db_name)),
        inbox_dir=str(paths_raw.get("inbox_dir", Paths.inbox_dir)),
        ledger_dir=str(paths_raw.get("ledger_dir", Paths.ledger_dir)),
        reports_dir=str(paths_raw.get("reports_dir", Paths.reports_dir)),
        export_dir=str(paths_raw.get("export_dir", Paths.export_dir)),
        logs_dir=str(paths_raw.get("logs_dir", Paths.logs_dir)),
    )
    th_raw = _section(data, "thresholds")
    thresholds = Thresholds(
        deviation_ratio=float(th_raw.get("deviation_ratio", Thresholds.deviation_ratio)),
        min_history_periods=int(th_raw.get("min_history_periods", Thresholds.min_history_periods)),
        missing_rate_max=float(th_raw.get("missing_rate_max", Thresholds.missing_rate_max)),
        constant_run=int(th_raw.get("constant_run", Thresholds.constant_run)),
        zero_rate_max=float(th_raw.get("zero_rate_max", Thresholds.zero_rate_max)),
        step_ratio=float(th_raw.get("step_ratio", Thresholds.step_ratio)),
    )
    sch_raw = _section(data, "schedule")
    schedule = Schedule(
        enabled=bool(sch_raw.get("enabled", Schedule.enabled)),
        monthly_closing_day=int(sch_raw.get("monthly_closing_day", Schedule.monthly_closing_day)),
    )
    int_raw = _section(data, "integration")
    integration = Integration(
        energy_meter_base_url=str(
            os.environ.get("ENERGY_METER_BASE_URL", int_raw.get("energy_meter_base_url", ""))
        ),
        itsm_base_url=str(
            os.environ.get("ITSM_BASE_URL", int_raw.get("itsm_base_url", ""))
        ),
        meter_view=str(int_raw.get("meter_view", Integration.meter_view)),
    )
    # [priority] 段（Task 24）：只追加读取，不动既有段；缺省时用默认值
    pri_raw = _section(data, "priority")
    exclude_raw = pri_raw.get("exclude_detectors", [])
    if not isinstance(exclude_raw, list):
        raise ConfigError("config.toml [priority] exclude_detectors 必须是列表")
    priority = Priority(
        axis=str(pri_raw.get("axis", Priority.axis)),
        exclude_detectors=[str(x) for x in exclude_raw],
    )
    return AppConfig(
        paths=paths,
        thresholds=thresholds,
        schedule=schedule,
        integration=integration,
        priority=priority,
    )


#: config.toml 中禁止出现的密钥样式键名片段（凭据只走环境变量）
_FORBIDDEN_SECRET_FRAGMENTS = (
    "token",
    "password",
    "api_key",
    "secret",
    "credential",
)


def _forbid_secrets(data: dict[str, Any], path: Path) -> None:
    """config.toml 里出现任何 token/password/api_key/secret/credential 样式键即报错。"""

    def walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                lowered = str(key).lower()
                if any(frag in lowered for frag in _FORBIDDEN_SECRET_FRAGMENTS):
                    if value not in ("", None, [], {}):
                        raise ConfigError(
                            f"config.toml（{path}）[{prefix}{key}] 不得存放凭据："
                            f"凭据一律从环境变量读取"
                        )
                walk(value, f"{prefix}{key}.")

    walk(data, "")


def _default_config_path() -> Path:
    """默认 config.toml：先找项目子目录，再找用户数据目录。"""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "config.toml"
        if candidate.exists():
            return candidate
    return user_data_dir() / "config.toml"


def resolve_db_path(config: AppConfig | None = None) -> Path:
    """台账 SQLite 路径：用户数据目录下（可用 ENERGY_DETECT_DB_PATH 覆盖）。"""
    override = os.environ.get("ENERGY_DETECT_DB_PATH", "").strip()
    if override:
        return Path(override)
    cfg = config or load_app_config()
    return user_data_dir() / cfg.paths.db_name


__all__ = [
    "CREDENTIAL_VARS",
    "MODEL_VARS",
    "AppConfig",
    "ConfigError",
    "Credentials",
    "Integration",
    "ModelSettings",
    "Paths",
    "Priority",
    "Schedule",
    "Thresholds",
    "load_app_config",
    "load_credentials",
    "load_model_settings",
    "resolve_db_path",
    "user_data_dir",
]