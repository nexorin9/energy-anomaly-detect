"""内部数据模型。

Task 1 落竖切所需的读数与判定模型；Task 4 补全院内台账与闭环所需模型：
``MeterChange``（换表/倍率）/ ``BuildingSchedule``（楼栋作息）/
``PastConclusion``（往次结论）/ ``Ticket``（核查单）/ ``Receipt``（回执）/
``AuditRecord``（审计），并配套 ``ledger.py`` 的 SQLite 台账。

字段口径见 ``spec.md``「最小数据格式与字段要求」；所有读数统一由三条入站
adapter 产出，保证同一份样例走三条路得到同一个结构。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

#: 院内统一时区。抄表表上的日期多为无时区的本地日期，读数一律按院内本地时区解释。
CN_TZ = timezone(timedelta(hours=8))

#: 计量类型 → 计量单位
ENERGY_UNITS: dict[str, str] = {
    "electric": "kWh",
    "water": "m3",
    "steam": "t",
}

#: 单位字面量 → 计量类型
UNIT_TO_ENERGY_TYPE: dict[str, str] = {
    "kwh": "electric",
    "kw·h": "electric",
    "m3": "water",
    "m³": "water",
    "t": "steam",
    "吨": "steam",
}

#: 表计状态字面量 → 内部状态枚举
STATUS_MAP: dict[str, str] = {
    "正常": "normal",
    "normal": "normal",
    "故障": "fault",
    "fault": "fault",
    "停用": "stopped",
    "stopped": "stopped",
}


@dataclass(frozen=True)
class MeterReading:
    """一条分项表计读数（三条入站 adapter 的统一产出结构）。

    ``source_row`` 是抄表源表里的行号（1 起，含表头占位），界面上可据此
    点回原始抄表行核对，是本产品区别于「只给一个告警分数」的关键。
    """

    meter_id: str
    building_code: str
    dept_code: str
    energy_type: str
    unit: str
    read_ts: datetime
    cum_value: float
    period_value: float
    multiplier: float = 1.0
    meter_model: str = ""
    status: str = "normal"
    source_row: int = 0
    flags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.meter_id:
            raise ValueError("meter_id 不能为空")
        if self.energy_type not in ENERGY_UNITS:
            raise ValueError(f"未知计量类型：{self.energy_type}")
        if self.unit != ENERGY_UNITS[self.energy_type]:
            raise ValueError(
                f"单位与计量类型不匹配：{self.energy_type} 应为 {ENERGY_UNITS[self.energy_type]}，实为 {self.unit}"
            )
        if self.multiplier <= 0:
            raise ValueError(f"倍率必须为正数，实为 {self.multiplier}")
        if self.status not in ("normal", "fault", "stopped"):
            raise ValueError(f"未知表计状态：{self.status}")

    @property
    def period(self) -> str:
        """期间标签（``YYYY-MM``），用于按期间分组与台账索引。"""
        return self.read_ts.strftime("%Y-%m")

    def to_row(self) -> dict[str, Any]:
        """导出为核查单/台账使用的扁平字典。"""
        return {
            "meter_id": self.meter_id,
            "building_code": self.building_code,
            "dept_code": self.dept_code,
            "energy_type": self.energy_type,
            "unit": self.unit,
            "read_ts": self.read_ts.isoformat(),
            "period": self.period,
            "cum_value": self.cum_value,
            "period_value": self.period_value,
            "multiplier": self.multiplier,
            "meter_model": self.meter_model,
            "status": self.status,
            "source_row": self.source_row,
            "flags": "|".join(self.flags),
        }


@dataclass(frozen=True)
class EvidenceRow:
    """证据行：窗口内逐采样点，可点回抄表源行。"""

    ts: datetime
    value: float
    baseline: float | None
    z: float | None
    source_row: int


@dataclass(frozen=True)
class Verdict:
    """一条判定（待核查候选）。

    判定只描述「偏离了什么」，不下定性结论；是否派单由人确认。
    """

    meter_id: str
    building_code: str
    dept_code: str
    energy_type: str
    unit: str
    period: str
    read_ts: datetime
    current_value: float
    baseline_mean: float
    baseline_periods: tuple[str, ...]
    dev_ratio: float
    dev_pct: float
    direction: str
    threshold: float
    detector_name: str
    source_row: int
    evidence_rows: tuple[EvidenceRow, ...] = ()
    flags: tuple[str, ...] = field(default_factory=tuple)
    #: 异常形态（阶跃/漂移/恒值/单点尖峰/离群团），id 29 形态分类器产出。
    shape: str = ""
    #: 判定三态之一：anomaly（异常候选）/ normal（正常）/ abstained（不可判定）。
    outcome: str = "anomaly"
    #: 拒判原因枚举（基线不足/缺失率超阈/口径不明/实体未绑定），仅 abstained 时有值。
    abstain_reason: str = ""
    #: 检测计划留痕 {detector_name, contamination, source}，id 8/10 产出。
    detector_plan: dict[str, Any] | None = None
    #: 可信度门控结果（normal / low_confidence），id 31 产出。
    confidence: str = ""
    #: 往次结论带出（meter_id+anomaly_type 最近一次），id 38 产出。
    past_conclusion: str = ""

    @property
    def evidence_count(self) -> int:
        return len(self.evidence_rows)


@dataclass(frozen=True)
class MeterChange:
    """换表 / 倍率事件（院内台账，决定基线在哪分段）。

    业务键 ``meter_id + change_date``；重复导入按业务键 upsert 并留审计（id 20）。
    """

    meter_id: str
    old_meter_no: str
    new_meter_no: str
    change_date: datetime
    multiplier_before: float
    multiplier_after: float
    reason: str = ""
    source_file: str = ""
    source_row: int = 0

    def __post_init__(self) -> None:
        if not self.meter_id:
            raise ValueError("meter_id 不能为空")
        if self.multiplier_before <= 0 or self.multiplier_after <= 0:
            raise ValueError("换表前后倍率必须为正数")

    def to_row(self) -> dict[str, Any]:
        return {
            "meter_id": self.meter_id,
            "old_meter_no": self.old_meter_no,
            "new_meter_no": self.new_meter_no,
            "change_date": self.change_date.isoformat(),
            "multiplier_before": self.multiplier_before,
            "multiplier_after": self.multiplier_after,
            "reason": self.reason,
            "source_file": self.source_file,
            "source_row": self.source_row,
        }


@dataclass(frozen=True)
class BuildingSchedule:
    """楼栋作息（院内台账，决定工作日白天/夜间/周末/节假日怎么分桶）。

    ``window_start`` / ``window_end`` 为 ``HH:MM`` 字面量；跨零点窗口
    （如 ``19:00``–``07:00``）由基线层切成两段（id 21）。
    """

    building_code: str
    day_type: str
    window_start: str
    window_end: str
    label: str = ""
    source_file: str = ""
    source_row: int = 0

    DAY_TYPES = ("workday", "weekend", "holiday")

    def __post_init__(self) -> None:
        if not self.building_code:
            raise ValueError("building_code 不能为空")
        if self.day_type not in self.DAY_TYPES:
            raise ValueError(f"未知 day_type：{self.day_type}")
        for name, value in (("window_start", self.window_start), ("window_end", self.window_end)):
            parts = value.split(":")
            if len(parts) != 2 or not all(p.isdigit() for p in parts):
                raise ValueError(f"{name} 必须为 HH:MM 字面量，实为 {value!r}")
            if not (0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59):
                raise ValueError(f"{name} 超出范围：{value!r}")

    def to_row(self) -> dict[str, Any]:
        return {
            "building_code": self.building_code,
            "day_type": self.day_type,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "label": self.label,
            "source_file": self.source_file,
            "source_row": self.source_row,
        }


@dataclass(frozen=True)
class PastConclusion:
    """往次核查结论（经验库回流，下轮同类异常自动带出）。"""

    meter_id: str
    anomaly_type: str
    window_start: str
    conclusion: str
    checked_by: str
    checked_at: datetime
    work_order_no: str = ""

    def __post_init__(self) -> None:
        if not self.meter_id or not self.anomaly_type:
            raise ValueError("meter_id 与 anomaly_type 不能为空")
        if not self.conclusion:
            raise ValueError("conclusion 不能为空")

    def to_row(self) -> dict[str, Any]:
        return {
            "meter_id": self.meter_id,
            "anomaly_type": self.anomaly_type,
            "window_start": self.window_start,
            "conclusion": self.conclusion,
            "checked_by": self.checked_by,
            "checked_at": self.checked_at.isoformat(),
            "work_order_no": self.work_order_no,
        }


@dataclass(frozen=True)
class Ticket:
    """核查单（本产品真正的产物，字段与 spec.md「输出闭环」body 规范逐字对齐）。

    核查单必须带「机器初判 · 待人工复核」标记；不含任何定性结论词。
    """

    title: str
    building_code: str
    dept_code: str
    meter_id: str
    period: str
    energy_type: str
    window_start: str
    window_end: str
    dev_ratio: float
    direction: str
    anomaly_type: str
    hypothesis: tuple[str, ...]
    next_checks: tuple[str, ...]
    evidence_rows: tuple[EvidenceRow, ...]
    detector_plan: dict[str, Any]
    reported_by: str
    reported_at: datetime
    machine_preliminary: bool = True
    verdict_id: int = 0

    def __post_init__(self) -> None:
        for name in ("detector_name", "contamination", "source"):
            if name not in self.detector_plan:
                raise ValueError(f"detector_plan 缺少留痕字段：{name}")
        if not self.evidence_rows:
            raise ValueError("核查单必须至少带一条证据行")

    def to_body(self) -> dict[str, Any]:
        """导出为 ITSM 写回 body（字段序与 spec.md 输出闭环一致）。"""
        return {
            "title": self.title,
            "building_code": self.building_code,
            "dept_code": self.dept_code,
            "meter_id": self.meter_id,
            "period": self.period,
            "energy_type": self.energy_type,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "dev_ratio": self.dev_ratio,
            "direction": self.direction,
            "anomaly_type": self.anomaly_type,
            "hypothesis": list(self.hypothesis),
            "next_checks": list(self.next_checks),
            "evidence_rows": [
                {
                    "ts": r.ts.isoformat(),
                    "value": r.value,
                    "baseline": r.baseline,
                    "z": r.z,
                    "source_row": r.source_row,
                }
                for r in self.evidence_rows
            ],
            "detector_plan": {
                "detector_name": self.detector_plan["detector_name"],
                "contamination": self.detector_plan["contamination"],
                "source": self.detector_plan["source"],
            },
            "reported_by": self.reported_by,
            "reported_at": self.reported_at.isoformat(),
        }


@dataclass(frozen=True)
class Receipt:
    """ITSM 派单回执（work_order_no 落本地台账，可按 (meter_id, period) 反查）。"""

    work_order_no: str
    idempotency_key: str
    status: str
    meter_id: str
    period: str
    anomaly_type: str = ""
    request_body: str = ""
    dispatched_at: datetime = field(default_factory=lambda: datetime.now(CN_TZ))
    ticket_id: int = 0

    def __post_init__(self) -> None:
        if not self.work_order_no:
            raise ValueError("work_order_no 不能为空")
        if not self.idempotency_key:
            raise ValueError("idempotency_key 不能为空")

    def to_row(self) -> dict[str, Any]:
        return {
            "work_order_no": self.work_order_no,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "meter_id": self.meter_id,
            "period": self.period,
            "anomaly_type": self.anomaly_type,
            "request_body": self.request_body,
            "dispatched_at": self.dispatched_at.isoformat(),
            "ticket_id": self.ticket_id,
        }


@dataclass(frozen=True)
class AuditRecord:
    """审计记录：判定链、状态迁移、派单、模型调用、拒判都留痕。

    ``actor`` 区分系统自动（system）、人工确认（confirm:工号）与 ITSM 回执
    （itsm:work_order_no）；非法状态迁移被拒时也写一条（谁、何时、从哪到哪、
    被拒原因，id 12）。
    """

    ts: datetime
    actor: str
    action: str
    meter_id: str = ""
    period: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    reason: str = ""

    def __post_init__(self) -> None:
        if not self.action:
            raise ValueError("action 不能为空")
        if not self.actor:
            raise ValueError("actor 不能为空")

    def to_row(self) -> dict[str, Any]:
        return {
            "ts": self.ts.isoformat(),
            "actor": self.actor,
            "action": self.action,
            "meter_id": self.meter_id,
            "period": self.period,
            "detail": self.detail,
            "reason": self.reason,
        }
