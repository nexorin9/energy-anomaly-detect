"""结构化日志 + 错误码表 + 运行摘要（Task 47）。

院内桌面程序长期无人值守，必须能一眼看出这一批跑得对不对。

- **结构化日志**：JSON 行（每行含时间、级别、模块、事件、关键字段），
  日志路径在**用户数据目录**（``config.user_data_dir()/logs``），不写项目子目录；
- **统一错误码表**：每类失败一个稳定错误码 + 固定中文文案，覆盖
  凭据过期 / 期间未结算 / 视图不存在 / 限流 / 编码错 / 缺列 / 越权写入 /
  模型不可达 / 幂等命中等全部分支（与 ``ingest.base`` / ``gateway`` /
  ``config`` / ``ledger`` 各异常类的 ``error_code`` 属性交叉对齐，
  ``tests/test_observability.py`` 机检）；
- **运行摘要**：批次耗时、判定条数、拒判条数、坏表分流条数、失败条数、
  fallback 使用次数——每次跑批结束后的固定摘要段。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import load_app_config, user_data_dir
from .models import CN_TZ


# ---------------------------------------------------------------------------
# 统一错误码表
# ---------------------------------------------------------------------------

#: 错误码注册表：error_code → (失败类别, 固定中文文案)
#: 类别覆盖 spec「取数形态清单」全部失败路径 + 模型网关 + 台账 + ITSM 出站。
ERROR_CODES: dict[str, tuple[str, str]] = {
    # --- 入站：文件投递 ---
    "INGEST_FILE_FORMAT": ("文件格式不合法", "抄表文件格式不合法（表头不可识别或类型不支持）"),
    "INGEST_MISSING_COLUMN": ("缺列", "抄表文件缺少必需列，请核对字段规范后重传"),
    "INGEST_ENCODING": ("编码错", "抄表文件编码无法识别（非 utf-8/gb18030），请另存后重传"),
    # --- 入站：只读 SQL 视图 ---
    "INGEST_DB_CONNECT": ("数据库连不上", "无法连接能源平台数据库，请检查网络与 DSN"),
    "INGEST_PERMISSION_DENIED": ("越权读写", "只读账号缺 SELECT 权限，请信息科授予视图读权限"),
    "INGEST_VIEW_NOT_FOUND": ("视图不存在", "能源平台视图不存在（可能已改名），请信息科核对视图名"),
    # --- 入站：能源平台 HTTP ---
    "INGEST_TOKEN_EXPIRED": ("凭据过期", "ENERGY_METER_TOKEN 已过期，去设置页更新凭据"),
    "INGEST_PERIOD_NOT_SETTLED": ("期间未结算", "该期间未结算"),
    "INGEST_RATE_LIMITED": ("限流", "能源平台限流（HTTP 429），退避重试后仍被限流"),
    "INGEST_TIMEOUT": ("请求超时", "能源平台请求超时，重试后仍未返回"),
    "INGEST_PARTIAL_RESULT": ("部分成功", "仅取回部分数据，本批不完整，不得写入台账"),
    # --- 模型网关 ---
    "MODEL_GATEWAY_ERROR": ("模型网关错误", "模型网关调用失败"),
    "MODEL_HTTP_ERROR": ("模型 HTTP 错误", "模型端点返回 HTTP 错误"),
    "MODEL_UNAVAILABLE": ("模型不可达", "模型端点不可达（超时或重试耗尽），已降级为规则路由/固定模板"),
    "MODEL_SCHEMA_INVALID": ("模型输出不合规", "模型输出不符合 schema，已丢弃并降级"),
    # --- 配置与台账 ---
    "CONFIG_ERROR": ("配置错误", "配置或凭据环境变量缺失/非法，请核对 .env.example 与 config.toml"),
    "LEDGER_ERROR": ("台账错误", "本地台账写入或查询失败"),
    # --- 出站：ITSM 工单写回（id 37 客户端按此对齐） ---
    "ITSM_IDEMPOTENT_HIT": ("幂等命中", "同一 Idempotency-Key 已派单，返回原回执号，不产生第二张单"),
    "ITSM_FIELD_INVALID": ("字段不合规", "ITSM 工单字段不合规（HTTP 422），请核对字段规范"),
    "ITSM_FORBIDDEN": ("越权写入", "ITSM token 无写工单权限（HTTP 403），请动力科信息岗核对凭据"),
    "ITSM_SERVER_ERROR": ("ITSM 服务错误", "ITSM 服务端错误（5xx），退避重投，重试耗尽进本地待发队列"),
}

#: 失败类别 → 错误码（一个类别至少一个稳定码；查表用）
ERROR_CATEGORY_TO_CODES: dict[str, list[str]] = {}
for _code, (_category, _message) in ERROR_CODES.items():
    ERROR_CATEGORY_TO_CODES.setdefault(_category, []).append(_code)


def error_category(error_code: str) -> str:
    """按错误码查失败类别；未登记码返回「未登记错误」。"""
    entry = ERROR_CODES.get(error_code)
    return entry[0] if entry else "未登记错误"


def error_message(error_code: str) -> str:
    """按错误码查固定中文文案；未登记码返回兜底文案。"""
    entry = ERROR_CODES.get(error_code)
    return entry[1] if entry else f"未登记的错误码 {error_code}，请联系信息科"


# ---------------------------------------------------------------------------
# 结构化日志（JSON 行）
# ---------------------------------------------------------------------------


class StructuredLogger:
    """JSON 行结构化日志：每行含 ts / level / module / event + 关键字段。

    默认写用户数据目录下的 ``logs/energy_detect.log.jsonl``（不写项目子目录）；
    测试与便携部署可显式传 ``path``。逐行 flush（无人值守排障要能 tails -f）。
    线程安全（后台 worker 与桌面窗口共享）。
    """

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            cfg = load_app_config()
            path = user_data_dir() / cfg.paths.logs_dir / "energy_detect.log.jsonl"
        self.path = Path(path)
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, level: str, module: str, event: str, **fields: Any) -> dict[str, Any]:
        """写一条日志，返回该行 dict（供测试断言）。"""
        if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            raise ValueError(f"未知日志级别：{level}")
        record: dict[str, Any] = {
            "ts": datetime.now(CN_TZ).isoformat(timespec="milliseconds"),
            "level": level,
            "module": module,
            "event": event,
        }
        # 关键字段平铺；值必须 JSON 可序列化（不可序列化的转 str）
        for key, value in fields.items():
            try:
                json.dumps(value, ensure_ascii=False)
                record[key] = value
            except (TypeError, ValueError):
                record[key] = str(value)
        line = json.dumps(record, ensure_ascii=False, sort_keys=False)
        with self._lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
        return record

    def debug(self, module: str, event: str, **fields: Any) -> None:
        self.log("DEBUG", module, event, **fields)

    def info(self, module: str, event: str, **fields: Any) -> None:
        self.log("INFO", module, event, **fields)

    def warning(self, module: str, event: str, **fields: Any) -> None:
        self.log("WARNING", module, event, **fields)

    def error(self, module: str, event: str, **fields: Any) -> None:
        self.log("ERROR", module, event, **fields)

    def read_lines(self) -> list[dict[str, Any]]:
        """回读全部日志行（测试与排障用）。"""
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
        return out


# ---------------------------------------------------------------------------
# 运行摘要
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunSummary:
    """一次跑批的固定摘要段：能源岗在看结果前先扫一眼。"""

    batch_id: str
    started_at: datetime
    finished_at: datetime
    duration_s: float
    readings_count: int = 0  # 入站读数条数
    rejected_rows_count: int = 0  # 入站被拒行数
    verdict_count: int = 0  # 判定条数（异常 + 正常 + 不可判定 + 坏表）
    anomaly_count: int = 0  # 异常候选条数（进待核查队列）
    normal_count: int = 0  # 正常条数
    abstained_count: int = 0  # 拒判条数（不可判定清单）
    fault_count: int = 0  # 坏表分流条数（已知异常·挂账）
    failed_count: int = 0  # 失败条数（检测器/取数失败，不中断整批）
    fallback_count: int = 0  # fallback 使用次数（选型/归因降级）
    notes: tuple[str, ...] = field(default=())

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "duration_s": round(self.duration_s, 3),
            "readings_count": self.readings_count,
            "rejected_rows_count": self.rejected_rows_count,
            "verdict_count": self.verdict_count,
            "anomaly_count": self.anomaly_count,
            "normal_count": self.normal_count,
            "abstained_count": self.abstained_count,
            "fault_count": self.fault_count,
            "failed_count": self.failed_count,
            "fallback_count": self.fallback_count,
            "notes": list(self.notes),
        }

    def render(self) -> str:
        """终端/界面展示用的一行式摘要。"""
        return (
            f"批次 {self.batch_id} 耗时 {self.duration_s:.1f}s｜"
            f"读数 {self.readings_count}（拒行 {self.rejected_rows_count}）｜"
            f"判定 {self.verdict_count}：异常候选 {self.anomaly_count} / "
            f"正常 {self.normal_count} / 不可判定 {self.abstained_count} / "
            f"坏表挂账 {self.fault_count}｜失败 {self.failed_count}｜"
            f"fallback {self.fallback_count} 次"
        )


def summarize_batch(
    batch_id: str,
    started_at: datetime,
    finished_at: datetime,
    *,
    readings_count: int = 0,
    rejected_rows_count: int = 0,
    anomaly_count: int = 0,
    normal_count: int = 0,
    abstained_count: int = 0,
    fault_count: int = 0,
    failed_count: int = 0,
    fallback_count: int = 0,
    notes: tuple[str, ...] = (),
) -> RunSummary:
    """组装运行摘要（判定条数 = 异常 + 正常 + 不可判定 + 坏表）。"""
    return RunSummary(
        batch_id=batch_id,
        started_at=started_at,
        finished_at=finished_at,
        duration_s=max(0.0, (finished_at - started_at).total_seconds()),
        readings_count=readings_count,
        rejected_rows_count=rejected_rows_count,
        verdict_count=anomaly_count + normal_count + abstained_count + fault_count,
        anomaly_count=anomaly_count,
        normal_count=normal_count,
        abstained_count=abstained_count,
        fault_count=fault_count,
        failed_count=failed_count,
        fallback_count=fallback_count,
        notes=notes,
    )


__all__ = [
    "ERROR_CATEGORY_TO_CODES",
    "ERROR_CODES",
    "RunSummary",
    "StructuredLogger",
    "error_category",
    "error_message",
    "summarize_batch",
]