"""SQLite 台账：schema + 仓储 + 版本迁移（Task 4）。

状态存本地 SQLite（用户数据目录，路径可配）。十组表：

- ``meter_reading``   表计台账（三条入站 adapter 的统一落库）
- ``meter_change``    换表 / 倍率事件（基线分段依据）
- ``building_schedule`` 楼栋作息（分桶基线依据）
- ``past_conclusion`` 经验库（往次核查结论回流）
- ``verdict``         判定（三态：异常候选 / 正常 / 不可判定）
- ``ticket``          核查单（字段与 spec.md 输出闭环一致）
- ``receipt``         ITSM 派单回执（幂等键唯一）
- ``audit``           审计（判定链 / 迁移 / 派单 / 拒判留痕）
- ``model_call``      模型调用元数据（不落业务明细全文）
- ``batch_run``       跑批记录（id 45 迁移 v3：running/completed/interrupted 三态，
                      崩溃恢复只认 completed，中间态一律标 interrupted）

纪律：

- 索引按 ``(meter_id, period)``，判定与回执可反查完整链；
- 写入一律走事务 + 进程内写锁（跨进程单写者锁在 id 45 落地）；
- schema 版本化：``schema_version`` 表记录当前版本，``MIGRATIONS`` 按序补齐；
- 重复导入按业务键 upsert（读数 ``meter_id+period+source_row``、换表
  ``meter_id+change_date``、作息 ``building_code+day_type+window_start``、
  经验 ``meter_id+anomaly_type+window_start``、回执 ``idempotency_key``）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from .models import (
    CN_TZ,
    AuditRecord,
    BuildingSchedule,
    EvidenceRow,
    MeterChange,
    MeterReading,
    PastConclusion,
    Receipt,
    Ticket,
    Verdict,
)

#: 当前 schema 版本。新增迁移时追加 (version, sql) 并 +1。
SCHEMA_VERSION = 3

_MIGRATIONS: dict[int, str] = {
    1: """
CREATE TABLE IF NOT EXISTS meter_reading (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meter_id TEXT NOT NULL,
    building_code TEXT NOT NULL,
    dept_code TEXT NOT NULL,
    energy_type TEXT NOT NULL,
    unit TEXT NOT NULL,
    read_ts TEXT NOT NULL,
    period TEXT NOT NULL,
    cum_value REAL NOT NULL,
    period_value REAL NOT NULL,
    multiplier REAL NOT NULL DEFAULT 1.0,
    meter_model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'normal',
    source_row INTEGER NOT NULL DEFAULT 0,
    flags TEXT NOT NULL DEFAULT '',
    source_channel TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (meter_id, period, source_row)
);
CREATE INDEX IF NOT EXISTS idx_reading_meter_period ON meter_reading (meter_id, period);
CREATE INDEX IF NOT EXISTS idx_reading_period ON meter_reading (period);
CREATE INDEX IF NOT EXISTS idx_reading_building ON meter_reading (building_code, period);

CREATE TABLE IF NOT EXISTS meter_change (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meter_id TEXT NOT NULL,
    old_meter_no TEXT NOT NULL DEFAULT '',
    new_meter_no TEXT NOT NULL DEFAULT '',
    change_date TEXT NOT NULL,
    multiplier_before REAL NOT NULL,
    multiplier_after REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    source_row INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (meter_id, change_date)
);
CREATE INDEX IF NOT EXISTS idx_change_meter ON meter_change (meter_id, change_date);

CREATE TABLE IF NOT EXISTS building_schedule (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    building_code TEXT NOT NULL,
    day_type TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    source_file TEXT NOT NULL DEFAULT '',
    source_row INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (building_code, day_type, window_start)
);
CREATE INDEX IF NOT EXISTS idx_schedule_building ON building_schedule (building_code, day_type);

CREATE TABLE IF NOT EXISTS past_conclusion (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meter_id TEXT NOT NULL,
    anomaly_type TEXT NOT NULL,
    window_start TEXT NOT NULL,
    conclusion TEXT NOT NULL,
    checked_by TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    work_order_no TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (meter_id, anomaly_type, window_start)
);
CREATE INDEX IF NOT EXISTS idx_conclusion_meter ON past_conclusion (meter_id, anomaly_type);

CREATE TABLE IF NOT EXISTS verdict (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    meter_id TEXT NOT NULL,
    period TEXT NOT NULL,
    building_code TEXT NOT NULL DEFAULT '',
    dept_code TEXT NOT NULL DEFAULT '',
    energy_type TEXT NOT NULL DEFAULT '',
    unit TEXT NOT NULL DEFAULT '',
    read_ts TEXT NOT NULL DEFAULT '',
    current_value REAL,
    baseline_mean REAL,
    baseline_periods TEXT NOT NULL DEFAULT '',
    dev_ratio REAL,
    direction TEXT NOT NULL DEFAULT '',
    threshold REAL,
    outcome TEXT NOT NULL DEFAULT 'anomaly',
    shape TEXT NOT NULL DEFAULT '',
    abstain_reason TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT '',
    detector_plan TEXT NOT NULL DEFAULT '',
    evidence_rows TEXT NOT NULL DEFAULT '',
    past_conclusion TEXT NOT NULL DEFAULT '',
    flags TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (meter_id, period)
);
CREATE INDEX IF NOT EXISTS idx_verdict_meter_period ON verdict (meter_id, period);
CREATE INDEX IF NOT EXISTS idx_verdict_outcome ON verdict (outcome, period);

CREATE TABLE IF NOT EXISTS ticket (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    building_code TEXT NOT NULL,
    dept_code TEXT NOT NULL,
    meter_id TEXT NOT NULL,
    period TEXT NOT NULL,
    energy_type TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    dev_ratio REAL,
    direction TEXT NOT NULL,
    anomaly_type TEXT NOT NULL,
    hypothesis TEXT NOT NULL DEFAULT '[]',
    next_checks TEXT NOT NULL DEFAULT '[]',
    evidence_rows TEXT NOT NULL DEFAULT '[]',
    detector_plan TEXT NOT NULL DEFAULT '{}',
    reported_by TEXT NOT NULL,
    reported_at TEXT NOT NULL,
    machine_preliminary INTEGER NOT NULL DEFAULT 1,
    verdict_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (meter_id, period, anomaly_type)
);
CREATE INDEX IF NOT EXISTS idx_ticket_meter_period ON ticket (meter_id, period);

CREATE TABLE IF NOT EXISTS receipt (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    work_order_no TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT '',
    meter_id TEXT NOT NULL,
    period TEXT NOT NULL,
    anomaly_type TEXT NOT NULL DEFAULT '',
    request_body TEXT NOT NULL DEFAULT '',
    dispatched_at TEXT NOT NULL,
    ticket_id INTEGER NOT NULL DEFAULT 0,
    UNIQUE (idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_receipt_meter_period ON receipt (meter_id, period);

CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    meter_id TEXT NOT NULL DEFAULT '',
    period TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_meter_period ON audit (meter_id, period);
CREATE INDEX IF NOT EXISTS idx_audit_action ON audit (action, ts);

CREATE TABLE IF NOT EXISTS model_call (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    purpose TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    base_url_host TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER,
    prompt_sha256 TEXT NOT NULL DEFAULT '',
    response_sha256 TEXT NOT NULL DEFAULT '',
    schema_ok INTEGER,
    error_code TEXT NOT NULL DEFAULT '',
    fallback_used INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_model_call_ts ON model_call (ts);
""",
    2: """
ALTER TABLE verdict ADD COLUMN state TEXT NOT NULL DEFAULT 'pending_review';
CREATE INDEX IF NOT EXISTS idx_verdict_state ON verdict (state, period);

CREATE TABLE IF NOT EXISTS pending_send (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL,
    meter_id TEXT NOT NULL,
    period TEXT NOT NULL,
    anomaly_type TEXT NOT NULL DEFAULT '',
    ticket_body TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_pending_meter_period ON pending_send (meter_id, period);
""",
    3: """
CREATE TABLE IF NOT EXISTS batch_run (
    batch_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    readings_count INTEGER NOT NULL DEFAULT 0,
    verdict_count INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_batch_run_status ON batch_run (status, started_at);
""",
}

#: 判定 outcome → 台账初始状态（与 closure.state.OUTCOME_TO_STATE 保持一致；
#: 此处内联字面量避免 ledger ↔ closure 循环导入）。
VERDICT_OUTCOME_TO_STATE: dict[str, str] = {
    "normal": "normal",
    "anomaly": "pending_review",
    "known_fault": "known_fault",
    "abstained": "abstained",
}


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _loads(text: str, fallback: Any) -> Any:
    if not text:
        return fallback
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return fallback


def _dt(value: datetime) -> str:
    return value.isoformat()


def _parse_dt(text: str) -> datetime:
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CN_TZ)
    return dt


def _reading_from_row(row: sqlite3.Row) -> MeterReading:
    return MeterReading(
        meter_id=row["meter_id"],
        building_code=row["building_code"],
        dept_code=row["dept_code"],
        energy_type=row["energy_type"],
        unit=row["unit"],
        read_ts=_parse_dt(row["read_ts"]),
        cum_value=row["cum_value"],
        period_value=row["period_value"],
        multiplier=row["multiplier"],
        meter_model=row["meter_model"],
        status=row["status"],
        source_row=row["source_row"],
        flags=tuple(f for f in (row["flags"] or "").split("|") if f),
    )


def _evidence_rows_from_json(text: str) -> tuple[EvidenceRow, ...]:
    items = _loads(text, [])
    rows: list[EvidenceRow] = []
    for item in items:
        rows.append(
            EvidenceRow(
                ts=_parse_dt(item["ts"]),
                value=float(item["value"]),
                baseline=None if item.get("baseline") is None else float(item["baseline"]),
                z=None if item.get("z") is None else float(item["z"]),
                source_row=int(item["source_row"]),
            )
        )
    return tuple(rows)


def _evidence_row_to_json(row: EvidenceRow) -> dict[str, Any]:
    return {
        "ts": row.ts.isoformat(),
        "value": row.value,
        "baseline": row.baseline,
        "z": row.z,
        "source_row": row.source_row,
    }


class LedgerError(RuntimeError):
    """台账操作错误（带稳定错误码，供 observability 错误码表统一）。"""

    error_code = "LEDGER_ERROR"


class Ledger:
    """SQLite 台账仓储。

    用法::

        with Ledger(db_path) as ledger:
            ledger.migrate()
            ledger.upsert_readings(readings, channel="file")
            rows = ledger.query_readings(meter_id="E-M-201", period="2026-10")

    写操作串行化（进程内锁 + 事务）；跨进程单写者锁在 id 45 落地。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    # ------------------------------------------------------------------ 连接

    def connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._conn = conn
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "Ledger":
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ 迁移

    def schema_version(self) -> int:
        conn = self.connect()
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "schema_version" not in tables:
            return 0
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        return int(row["v"] or 0)

    def migrate(self) -> int:
        """把库补齐到 SCHEMA_VERSION；返回实际应用的迁移数（幂等）。

        每个版本一个事务：DDL 逐句执行，失败回滚，不会留下半套表。
        """
        conn = self.connect()
        with self._lock:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_version "
                "(version INTEGER NOT NULL, applied_at TEXT NOT NULL)"
            )
            conn.commit()
            current = self.schema_version()
            applied = 0
            for version in sorted(_MIGRATIONS):
                if version <= current:
                    continue
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in (s.strip() for s in _MIGRATIONS[version].split(";")):
                        if stmt:
                            conn.execute(stmt)
                    conn.execute(
                        "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                        (version, datetime.now(CN_TZ).isoformat()),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                applied += 1
            return applied

    # ------------------------------------------------------------------ 写入

    def _write(self, fn):
        conn = self.connect()
        with self._lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def upsert_readings(
        self, readings: Iterable[MeterReading], channel: str = ""
    ) -> int:
        """入库读数（按 meter_id+period+source_row upsert），返回写入条数。"""
        items = list(readings)

        def _run(conn: sqlite3.Connection) -> int:
            conn.executemany(
                """
                INSERT INTO meter_reading
                    (meter_id, building_code, dept_code, energy_type, unit, read_ts,
                     period, cum_value, period_value, multiplier, meter_model, status,
                     source_row, flags, source_channel)
                VALUES (:meter_id, :building_code, :dept_code, :energy_type, :unit,
                        :read_ts, :period, :cum_value, :period_value, :multiplier,
                        :meter_model, :status, :source_row, :flags, :source_channel)
                ON CONFLICT (meter_id, period, source_row) DO UPDATE SET
                    building_code=excluded.building_code,
                    dept_code=excluded.dept_code,
                    energy_type=excluded.energy_type,
                    unit=excluded.unit,
                    read_ts=excluded.read_ts,
                    cum_value=excluded.cum_value,
                    period_value=excluded.period_value,
                    multiplier=excluded.multiplier,
                    meter_model=excluded.meter_model,
                    status=excluded.status,
                    flags=excluded.flags,
                    source_channel=excluded.source_channel
                """,
                [
                    {
                        "meter_id": r.meter_id,
                        "building_code": r.building_code,
                        "dept_code": r.dept_code,
                        "energy_type": r.energy_type,
                        "unit": r.unit,
                        "read_ts": _dt(r.read_ts),
                        "period": r.period,
                        "cum_value": r.cum_value,
                        "period_value": r.period_value,
                        "multiplier": r.multiplier,
                        "meter_model": r.meter_model,
                        "status": r.status,
                        "source_row": r.source_row,
                        "flags": "|".join(r.flags),
                        "source_channel": channel,
                    }
                    for r in items
                ],
            )
            return len(items)

        return self._write(_run)

    def upsert_meter_change(self, change: MeterChange) -> bool:
        """按 meter_id+change_date upsert；返回 True=新插入，False=覆盖更新。"""

        def _run(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT id FROM meter_change WHERE meter_id=? AND change_date=?",
                (change.meter_id, _dt(change.change_date)),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO meter_change
                    (meter_id, old_meter_no, new_meter_no, change_date,
                     multiplier_before, multiplier_after, reason, source_file, source_row)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (meter_id, change_date) DO UPDATE SET
                    old_meter_no=excluded.old_meter_no,
                    new_meter_no=excluded.new_meter_no,
                    multiplier_before=excluded.multiplier_before,
                    multiplier_after=excluded.multiplier_after,
                    reason=excluded.reason,
                    source_file=excluded.source_file,
                    source_row=excluded.source_row,
                    updated_at=datetime('now')
                """,
                (
                    change.meter_id,
                    change.old_meter_no,
                    change.new_meter_no,
                    _dt(change.change_date),
                    change.multiplier_before,
                    change.multiplier_after,
                    change.reason,
                    change.source_file,
                    change.source_row,
                ),
            )
            return row is None

        return self._write(_run)

    def upsert_building_schedule(self, schedule: BuildingSchedule) -> bool:
        """按 building_code+day_type+window_start upsert；返回 True=新插入。"""

        def _run(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT id FROM building_schedule WHERE building_code=? AND day_type=? AND window_start=?",
                (schedule.building_code, schedule.day_type, schedule.window_start),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO building_schedule
                    (building_code, day_type, window_start, window_end, label,
                     source_file, source_row)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (building_code, day_type, window_start) DO UPDATE SET
                    window_end=excluded.window_end,
                    label=excluded.label,
                    source_file=excluded.source_file,
                    source_row=excluded.source_row,
                    updated_at=datetime('now')
                """,
                (
                    schedule.building_code,
                    schedule.day_type,
                    schedule.window_start,
                    schedule.window_end,
                    schedule.label,
                    schedule.source_file,
                    schedule.source_row,
                ),
            )
            return row is None

        return self._write(_run)

    def upsert_past_conclusion(self, conclusion: PastConclusion) -> bool:
        """按 meter_id+anomaly_type+window_start upsert；返回 True=新插入。"""

        def _run(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT id FROM past_conclusion WHERE meter_id=? AND anomaly_type=? AND window_start=?",
                (conclusion.meter_id, conclusion.anomaly_type, conclusion.window_start),
            ).fetchone()
            conn.execute(
                """
                INSERT INTO past_conclusion
                    (meter_id, anomaly_type, window_start, conclusion,
                     checked_by, checked_at, work_order_no)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (meter_id, anomaly_type, window_start) DO UPDATE SET
                    conclusion=excluded.conclusion,
                    checked_by=excluded.checked_by,
                    checked_at=excluded.checked_at,
                    work_order_no=excluded.work_order_no,
                    updated_at=datetime('now')
                """,
                (
                    conclusion.meter_id,
                    conclusion.anomaly_type,
                    conclusion.window_start,
                    conclusion.conclusion,
                    conclusion.checked_by,
                    _dt(conclusion.checked_at),
                    conclusion.work_order_no,
                ),
            )
            return row is None

        return self._write(_run)

    def save_verdict(self, verdict: Verdict, batch_id: int = 0) -> int:
        """落判定（同 meter_id+period 覆盖更新），返回 verdict id。

        初始状态由 outcome 映射（anomaly→pending_review / normal→normal /
        known_fault→known_fault / abstained→abstained，与
        ``closure.state.OUTCOME_TO_STATE`` 保持一致——此处内联映射避免
        循环导入）；**覆盖更新不动 state 列**（已派单/已结案的记录不因
        重跑被改回，状态只能由状态机迁移驱动，id 12）。
        """
        initial_state = VERDICT_OUTCOME_TO_STATE.get(verdict.outcome, "pending_review")

        def _run(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                INSERT INTO verdict
                    (meter_id, period, building_code, dept_code, energy_type, unit,
                     read_ts, current_value, baseline_mean, baseline_periods, dev_ratio,
                     direction, threshold, outcome, shape, abstain_reason, confidence,
                     detector_plan, evidence_rows, past_conclusion, flags, state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (meter_id, period) DO UPDATE SET
                    building_code=excluded.building_code,
                    dept_code=excluded.dept_code,
                    energy_type=excluded.energy_type,
                    unit=excluded.unit,
                    read_ts=excluded.read_ts,
                    current_value=excluded.current_value,
                    baseline_mean=excluded.baseline_mean,
                    baseline_periods=excluded.baseline_periods,
                    dev_ratio=excluded.dev_ratio,
                    direction=excluded.direction,
                    threshold=excluded.threshold,
                    outcome=excluded.outcome,
                    shape=excluded.shape,
                    abstain_reason=excluded.abstain_reason,
                    confidence=excluded.confidence,
                    detector_plan=excluded.detector_plan,
                    evidence_rows=excluded.evidence_rows,
                    past_conclusion=excluded.past_conclusion,
                    flags=excluded.flags,
                    created_at=datetime('now')
                """,
                (
                    verdict.meter_id,
                    verdict.period,
                    verdict.building_code,
                    verdict.dept_code,
                    verdict.energy_type,
                    verdict.unit,
                    _dt(verdict.read_ts),
                    verdict.current_value,
                    verdict.baseline_mean,
                    _dumps(list(verdict.baseline_periods)),
                    verdict.dev_ratio,
                    verdict.direction,
                    verdict.threshold,
                    verdict.outcome,
                    verdict.shape,
                    verdict.abstain_reason,
                    verdict.confidence,
                    _dumps(verdict.detector_plan or {}),
                    _dumps([_evidence_row_to_json(r) for r in verdict.evidence_rows]),
                    verdict.past_conclusion,
                    "|".join(verdict.flags),
                    initial_state,
                ),
            )
            return int(cur.lastrowid or 0)

        return self._write(_run)

    def query_verdict_state(self, meter_id: str, period: str) -> str | None:
        """查判定记录的当前状态（状态机用）；无记录返回 None。"""
        conn = self.connect()
        with self._lock:
            row = conn.execute(
                "SELECT state FROM verdict WHERE meter_id=? AND period=?",
                (meter_id, period),
            ).fetchone()
        return row["state"] if row else None

    def set_verdict_state(self, meter_id: str, period: str, state: str) -> None:
        """持久化状态机迁移后的状态（审计由 StateMachine 写）。"""
        def _run(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE verdict SET state=? WHERE meter_id=? AND period=?",
                (state, meter_id, period),
            )
        self._write(_run)

    def save_ticket(self, ticket: Ticket) -> int:
        """落核查单（同 meter_id+period+anomaly_type 覆盖更新），返回 ticket id。"""

        def _run(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                INSERT INTO ticket
                    (title, building_code, dept_code, meter_id, period, energy_type,
                     window_start, window_end, dev_ratio, direction, anomaly_type,
                     hypothesis, next_checks, evidence_rows, detector_plan,
                     reported_by, reported_at, machine_preliminary, verdict_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (meter_id, period, anomaly_type) DO UPDATE SET
                    title=excluded.title,
                    building_code=excluded.building_code,
                    dept_code=excluded.dept_code,
                    energy_type=excluded.energy_type,
                    window_start=excluded.window_start,
                    window_end=excluded.window_end,
                    dev_ratio=excluded.dev_ratio,
                    direction=excluded.direction,
                    hypothesis=excluded.hypothesis,
                    next_checks=excluded.next_checks,
                    evidence_rows=excluded.evidence_rows,
                    detector_plan=excluded.detector_plan,
                    reported_by=excluded.reported_by,
                    reported_at=excluded.reported_at,
                    machine_preliminary=excluded.machine_preliminary,
                    verdict_id=excluded.verdict_id,
                    created_at=datetime('now')
                """,
                (
                    ticket.title,
                    ticket.building_code,
                    ticket.dept_code,
                    ticket.meter_id,
                    ticket.period,
                    ticket.energy_type,
                    ticket.window_start,
                    ticket.window_end,
                    ticket.dev_ratio,
                    ticket.direction,
                    ticket.anomaly_type,
                    _dumps(list(ticket.hypothesis)),
                    _dumps(list(ticket.next_checks)),
                    _dumps([_evidence_row_to_json(r) for r in ticket.evidence_rows]),
                    _dumps(ticket.detector_plan),
                    ticket.reported_by,
                    _dt(ticket.reported_at),
                    1 if ticket.machine_preliminary else 0,
                    ticket.verdict_id,
                ),
            )
            return int(cur.lastrowid or 0)

        return self._write(_run)

    def save_receipt(self, receipt: Receipt) -> int:
        """落派单回执（幂等键唯一），返回 receipt id。"""

        def _run(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                INSERT INTO receipt
                    (work_order_no, idempotency_key, status, meter_id, period,
                     anomaly_type, request_body, dispatched_at, ticket_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (idempotency_key) DO UPDATE SET
                    work_order_no=excluded.work_order_no,
                    status=excluded.status,
                    request_body=excluded.request_body,
                    dispatched_at=excluded.dispatched_at,
                    ticket_id=excluded.ticket_id
                """,
                (
                    receipt.work_order_no,
                    receipt.idempotency_key,
                    receipt.status,
                    receipt.meter_id,
                    receipt.period,
                    receipt.anomaly_type,
                    receipt.request_body,
                    _dt(receipt.dispatched_at),
                    receipt.ticket_id,
                ),
            )
            return int(cur.lastrowid or 0)

        return self._write(_run)

    def add_audit(
        self,
        actor: str,
        action: str,
        meter_id: str = "",
        period: str = "",
        detail: dict[str, Any] | None = None,
        reason: str = "",
        ts: datetime | None = None,
    ) -> int:
        """写一条审计记录。"""
        record = AuditRecord(
            ts=ts or datetime.now(CN_TZ),
            actor=actor,
            action=action,
            meter_id=meter_id,
            period=period,
            detail=detail or {},
            reason=reason,
        )

        def _run(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                INSERT INTO audit (ts, actor, action, meter_id, period, detail, reason)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _dt(record.ts),
                    record.actor,
                    record.action,
                    record.meter_id,
                    record.period,
                    _dumps(record.detail),
                    record.reason,
                ),
            )
            return int(cur.lastrowid or 0)

        return self._write(_run)

    def record_model_call(
        self,
        *,
        purpose: str,
        model: str,
        base_url_host: str,
        latency_ms: int | None,
        prompt_sha256: str,
        response_sha256: str = "",
        schema_ok: bool | None,
        error_code: str = "",
        fallback_used: bool = False,
        ts: datetime | None = None,
    ) -> int:
        """落模型调用元数据（不落业务明细全文）。"""

        def _run(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                INSERT INTO model_call
                    (ts, purpose, model, base_url_host, latency_ms, prompt_sha256,
                     response_sha256, schema_ok, error_code, fallback_used)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _dt(ts or datetime.now(CN_TZ)),
                    purpose,
                    model,
                    base_url_host,
                    latency_ms,
                    prompt_sha256,
                    response_sha256,
                    None if schema_ok is None else (1 if schema_ok else 0),
                    error_code,
                    1 if fallback_used else 0,
                ),
            )
            return int(cur.lastrowid or 0)

        return self._write(_run)

    # ------------------------------------------------------------------ 查询

    def query_readings(
        self,
        meter_id: str | None = None,
        period: str | None = None,
        building_code: str | None = None,
    ) -> list[MeterReading]:
        sql = "SELECT * FROM meter_reading WHERE 1=1"
        params: list[Any] = []
        if meter_id is not None:
            sql += " AND meter_id=?"
            params.append(meter_id)
        if period is not None:
            sql += " AND period=?"
            params.append(period)
        if building_code is not None:
            sql += " AND building_code=?"
            params.append(building_code)
        sql += " ORDER BY meter_id, read_ts"
        conn = self.connect()
        with self._lock:
            rows = conn.execute(sql, params).fetchall()
        return [_reading_from_row(r) for r in rows]

    def query_meter_changes(self, meter_id: str) -> list[MeterChange]:
        conn = self.connect()
        with self._lock:
            rows = conn.execute(
                "SELECT * FROM meter_change WHERE meter_id=? ORDER BY change_date",
                (meter_id,),
            ).fetchall()
        return [
            MeterChange(
                meter_id=r["meter_id"],
                old_meter_no=r["old_meter_no"],
                new_meter_no=r["new_meter_no"],
                change_date=_parse_dt(r["change_date"]),
                multiplier_before=r["multiplier_before"],
                multiplier_after=r["multiplier_after"],
                reason=r["reason"],
                source_file=r["source_file"],
                source_row=r["source_row"],
            )
            for r in rows
        ]

    def query_schedules(
        self, building_code: str | None = None, day_type: str | None = None
    ) -> list[BuildingSchedule]:
        sql = "SELECT * FROM building_schedule WHERE 1=1"
        params: list[Any] = []
        if building_code is not None:
            sql += " AND building_code=?"
            params.append(building_code)
        if day_type is not None:
            sql += " AND day_type=?"
            params.append(day_type)
        sql += " ORDER BY building_code, day_type, window_start"
        conn = self.connect()
        with self._lock:
            rows = conn.execute(sql, params).fetchall()
        return [
            BuildingSchedule(
                building_code=r["building_code"],
                day_type=r["day_type"],
                window_start=r["window_start"],
                window_end=r["window_end"],
                label=r["label"],
                source_file=r["source_file"],
                source_row=r["source_row"],
            )
            for r in rows
        ]

    def latest_conclusion(
        self, meter_id: str, anomaly_type: str | None = None
    ) -> PastConclusion | None:
        sql = "SELECT * FROM past_conclusion WHERE meter_id=?"
        params: list[Any] = [meter_id]
        if anomaly_type is not None:
            sql += " AND anomaly_type=?"
            params.append(anomaly_type)
        sql += " ORDER BY checked_at DESC LIMIT 1"
        conn = self.connect()
        with self._lock:
            row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return PastConclusion(
            meter_id=row["meter_id"],
            anomaly_type=row["anomaly_type"],
            window_start=row["window_start"],
            conclusion=row["conclusion"],
            checked_by=row["checked_by"],
            checked_at=_parse_dt(row["checked_at"]),
            work_order_no=row["work_order_no"],
        )

    def query_receipt_by_key(self, idempotency_key: str) -> Receipt | None:
        conn = self.connect()
        with self._lock:
            row = conn.execute(
                "SELECT * FROM receipt WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
        return self._receipt_from_row(row) if row else None

    def query_receipts(
        self, meter_id: str | None = None, period: str | None = None
    ) -> list[Receipt]:
        sql = "SELECT * FROM receipt WHERE 1=1"
        params: list[Any] = []
        if meter_id is not None:
            sql += " AND meter_id=?"
            params.append(meter_id)
        if period is not None:
            sql += " AND period=?"
            params.append(period)
        sql += " ORDER BY dispatched_at"
        conn = self.connect()
        with self._lock:
            rows = conn.execute(sql, params).fetchall()
        return [self._receipt_from_row(r) for r in rows]

    @staticmethod
    def _receipt_from_row(row: sqlite3.Row) -> Receipt:
        return Receipt(
            work_order_no=row["work_order_no"],
            idempotency_key=row["idempotency_key"],
            status=row["status"],
            meter_id=row["meter_id"],
            period=row["period"],
            anomaly_type=row["anomaly_type"],
            request_body=row["request_body"],
            dispatched_at=_parse_dt(row["dispatched_at"]),
            ticket_id=row["ticket_id"],
        )

    def query_audit(
        self, meter_id: str | None = None, period: str | None = None, action: str | None = None
    ) -> list[AuditRecord]:
        sql = "SELECT * FROM audit WHERE 1=1"
        params: list[Any] = []
        if meter_id is not None:
            sql += " AND meter_id=?"
            params.append(meter_id)
        if period is not None:
            sql += " AND period=?"
            params.append(period)
        if action is not None:
            sql += " AND action=?"
            params.append(action)
        sql += " ORDER BY ts, id"
        conn = self.connect()
        with self._lock:
            rows = conn.execute(sql, params).fetchall()
        return [
            AuditRecord(
                ts=_parse_dt(r["ts"]),
                actor=r["actor"],
                action=r["action"],
                meter_id=r["meter_id"],
                period=r["period"],
                detail=_loads(r["detail"], {}),
                reason=r["reason"],
            )
            for r in rows
        ]

    def query_verdict(self, meter_id: str, period: str) -> Verdict | None:
        conn = self.connect()
        with self._lock:
            row = conn.execute(
                "SELECT * FROM verdict WHERE meter_id=? AND period=?",
                (meter_id, period),
            ).fetchone()
        if row is None:
            return None
        evidence = _evidence_rows_from_json(row["evidence_rows"])
        plan = _loads(row["detector_plan"], {}) or {}
        return Verdict(
            meter_id=row["meter_id"],
            building_code=row["building_code"],
            dept_code=row["dept_code"],
            energy_type=row["energy_type"],
            unit=row["unit"],
            period=row["period"],
            read_ts=_parse_dt(row["read_ts"]),
            current_value=row["current_value"],
            baseline_mean=row["baseline_mean"],
            baseline_periods=tuple(_loads(row["baseline_periods"], [])),
            dev_ratio=row["dev_ratio"],
            dev_pct=(row["dev_ratio"] or 0.0) * 100.0,
            direction=row["direction"],
            threshold=row["threshold"],
            detector_name=plan.get("detector_name", ""),
            source_row=evidence[-1].source_row if evidence else 0,
            evidence_rows=evidence,
            flags=tuple(f for f in (row["flags"] or "").split("|") if f),
            shape=row["shape"],
            outcome=row["outcome"],
            abstain_reason=row["abstain_reason"],
            detector_plan=plan or None,
            confidence=row["confidence"],
            past_conclusion=row["past_conclusion"],
        )

    def query_pending_review(self, period: str | None = None) -> list[Verdict]:
        """待核查队列（outcome=anomaly 且 state=pending_review 未派单），按 dev_ratio 降序。"""
        sql = "SELECT * FROM verdict WHERE outcome='anomaly' AND state='pending_review'"
        params: list[Any] = []
        if period is not None:
            sql += " AND period=?"
            params.append(period)
        sql += " ORDER BY ABS(dev_ratio) DESC"
        conn = self.connect()
        with self._lock:
            rows = conn.execute(sql, params).fetchall()
        out: list[Verdict] = []
        for row in rows:
            evidence = _evidence_rows_from_json(row["evidence_rows"])
            out.append(
                Verdict(
                    meter_id=row["meter_id"],
                    building_code=row["building_code"],
                    dept_code=row["dept_code"],
                    energy_type=row["energy_type"],
                    unit=row["unit"],
                    period=row["period"],
                    read_ts=_parse_dt(row["read_ts"]),
                    current_value=row["current_value"],
                    baseline_mean=row["baseline_mean"],
                    baseline_periods=tuple(_loads(row["baseline_periods"], [])),
                    dev_ratio=row["dev_ratio"],
                    dev_pct=(row["dev_ratio"] or 0.0) * 100.0,
                    direction=row["direction"],
                    threshold=row["threshold"],
                    detector_name=_loads(row["detector_plan"], {}).get("detector_name", ""),
                    source_row=evidence[-1].source_row if evidence else 0,
                    evidence_rows=evidence,
                    flags=tuple(f for f in (row["flags"] or "").split("|") if f),
                    shape=row["shape"],
                    outcome=row["outcome"],
                    abstain_reason=row["abstain_reason"],
                    detector_plan=_loads(row["detector_plan"], None),
                    confidence=row["confidence"],
                    past_conclusion=row["past_conclusion"],
                )
            )
        return out


    # ------------------------------------------------------------------ 待发队列（id 37）

    def add_pending_send(
        self,
        *,
        idempotency_key: str,
        meter_id: str,
        period: str,
        anomaly_type: str,
        ticket_body: str,
        last_error: str = "",
    ) -> int:
        """重试耗尽的派单进本地待发队列（人工可见、可手动重发），返回行 id。"""

        def _run(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                INSERT INTO pending_send
                    (idempotency_key, meter_id, period, anomaly_type, ticket_body,
                     attempts, last_error)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT (idempotency_key) DO UPDATE SET
                    attempts=attempts + 1,
                    last_error=excluded.last_error,
                    updated_at=datetime('now')
                """,
                (idempotency_key, meter_id, period, anomaly_type, ticket_body, last_error),
            )
            return int(cur.lastrowid or 0)

        return self._write(_run)

    def list_pending(self, meter_id: str | None = None, period: str | None = None) -> list[dict[str, Any]]:
        """待发队列条目（面板可见，不静默丢弃）。"""
        sql = "SELECT * FROM pending_send WHERE 1=1"
        params: list[Any] = []
        if meter_id is not None:
            sql += " AND meter_id=?"
            params.append(meter_id)
        if period is not None:
            sql += " AND period=?"
            params.append(period)
        sql += " ORDER BY created_at"
        conn = self.connect()
        with self._lock:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def clear_pending(self, idempotency_key: str) -> None:
        """派单成功后移出待发队列。"""

        def _run(conn: sqlite3.Connection) -> None:
            conn.execute("DELETE FROM pending_send WHERE idempotency_key=?", (idempotency_key,))

        self._write(_run)

    # ------------------------------------------------------------------ 跑批记录（id 45 · 迁移 v3）

    def start_batch(
        self, batch_id: str, *, readings_count: int = 0, trigger: str = ""
    ) -> None:
        """批次开始时写一条 ``running`` 记录（单事务）。

        中间态必须可恢复：进程在 ``finish_batch`` 前死亡时，启动崩溃恢复
        （``scheduler.recover_interrupted_batches``）把它标 ``interrupted``，
        **不把中间态当完成态**。``summary_json`` 里记触发方式与写者 pid，
        供排障与恢复判定使用。
        """
        import os  # 延迟导入：本段为 id 45 纯追加，不动模块头部

        payload = {
            "trigger": trigger,
            "writer_pid": os.getpid(),
        }

        def _run(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO batch_run
                    (batch_id, started_at, finished_at, status,
                     readings_count, verdict_count, summary_json)
                VALUES (?, ?, NULL, 'running', ?, 0, ?)
                ON CONFLICT (batch_id) DO UPDATE SET
                    started_at=excluded.started_at,
                    finished_at=NULL,
                    status='running',
                    readings_count=excluded.readings_count,
                    verdict_count=0,
                    summary_json=excluded.summary_json
                """,
                (
                    batch_id,
                    _dt(datetime.now(CN_TZ)),
                    readings_count,
                    _dumps(payload),
                ),
            )

        self._write(_run)

    def finish_batch(
        self,
        batch_id: str,
        *,
        status: str = "completed",
        readings_count: int = 0,
        verdict_count: int = 0,
        summary: dict[str, Any] | None = None,
    ) -> None:
        """批次结束时写终态（``completed`` / ``interrupted``），摘要落 ``summary_json``。

        只接受两个终态：``running`` 是中间态，只能由崩溃恢复改写；其他值
        （如 ``pending``）一律报错，防止把没跑完的批次伪装成完成。
        """
        if status not in ("completed", "interrupted"):
            raise LedgerError(
                f"batch_run 终态只允许 completed / interrupted，实为 {status!r}"
            )
        payload = dict(summary or {})

        def _run(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                UPDATE batch_run
                SET finished_at=?, status=?, readings_count=?, verdict_count=?, summary_json=?
                WHERE batch_id=?
                """,
                (
                    _dt(datetime.now(CN_TZ)),
                    status,
                    readings_count,
                    verdict_count,
                    _dumps(payload),
                    batch_id,
                ),
            )

        self._write(_run)

    def interrupt_batch(self, batch_id: str, *, reason: str = "") -> bool:
        """把一条 ``running`` 批次标 ``interrupted``（崩溃恢复用）；返回是否实际改写。

        只改 ``running`` 行：``completed`` 批次不动（完成态不可被恢复逻辑
        翻写）；``interrupted`` 重复恢复幂等（返回 False，不重复写审计）。
        """

        def _run(conn: sqlite3.Connection) -> bool:
            row = conn.execute(
                "SELECT status FROM batch_run WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if row is None or row["status"] != "running":
                return False
            conn.execute(
                "UPDATE batch_run SET status='interrupted', finished_at=? WHERE batch_id=?",
                (_dt(datetime.now(CN_TZ)), batch_id),
            )
            return True

        changed = self._write(_run)
        if changed:
            self.add_audit(
                actor="system",
                action="batch_interrupted",
                detail={"batch_id": batch_id},
                reason=reason or "启动恢复：批次中断（进程已死或未完成），不得当完成态",
            )
        return changed

    def query_batch(self, batch_id: str) -> dict[str, Any] | None:
        """查一条跑批记录（含 summary_json 原文）；无记录返回 None。"""
        conn = self.connect()
        with self._lock:
            row = conn.execute(
                "SELECT * FROM batch_run WHERE batch_id=?", (batch_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_batches(
        self, status: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        """跑批记录列表（可按状态过滤，按开始时间升序）。"""
        sql = "SELECT * FROM batch_run"
        params: list[Any] = []
        if status:
            sql += " WHERE status=?"
            params.append(status)
        sql += " ORDER BY started_at, batch_id"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        conn = self.connect()
        with self._lock:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]


def default_db_path() -> Path:
    """默认台账路径：用户数据目录（不落在项目子目录）。"""
    from .config import user_data_dir

    return user_data_dir() / "energy_detect.sqlite3"


__all__ = [
    "SCHEMA_VERSION",
    "VERDICT_OUTCOME_TO_STATE",
    "Ledger",
    "LedgerError",
    "default_db_path",
]
