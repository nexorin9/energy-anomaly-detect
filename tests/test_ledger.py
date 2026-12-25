"""Task 4 验收：SQLite 台账（schema + 仓储 + 迁移）。

断言：建库 → 写入 MeterReading → 按 (meter_id, period) 查到；
迁移一次后旧库仍可读；upsert 幂等；判定/核查单/回执/审计/经验库往返一致。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

import pytest

from energy_detect import ledger as led
from energy_detect.models import (
    CN_TZ,
    BuildingSchedule,
    EvidenceRow,
    MeterChange,
    MeterReading,
    PastConclusion,
    Receipt,
    Ticket,
    Verdict,
)


def _reading(meter_id: str = "E-M-201", period_row: int = 16, value: float = 7500.0) -> MeterReading:
    return MeterReading(
        meter_id=meter_id,
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        read_ts=datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ),
        cum_value=75000.0,
        period_value=value,
        multiplier=1.0,
        meter_model="DTZ-3",
        status="normal",
        source_row=period_row,
        flags=("metric_unset",) if period_row == 99 else (),
    )


def _verdict(meter_id: str = "E-M-201", period: str = "2026-10") -> Verdict:
    return Verdict(
        meter_id=meter_id,
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        period=period,
        read_ts=datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ),
        current_value=7500.0,
        baseline_mean=5100.0,
        baseline_periods=("2026-08", "2026-09"),
        dev_ratio=0.471,
        dev_pct=47.1,
        direction="high",
        threshold=0.30,
        detector_name="spectral_residual",
        source_row=16,
        evidence_rows=(
            EvidenceRow(datetime(2026, 9, 30, 8, 0, tzinfo=CN_TZ), 5100.0, 5100.0, -0.2, 14),
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        flags=(),
        shape="step_up",
        outcome="anomaly",
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
        confidence="normal",
    )


def _ticket(meter_id: str = "E-M-201", period: str = "2026-10") -> Ticket:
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
        anomaly_type="deviation_high",
        hypothesis=("疑似夜间空调启停变化",),
        next_checks=("查该楼层夜间空调启停记录",),
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
        reported_by="能源管理岗-张某",
        reported_at=datetime(2026, 11, 2, 9, 30, tzinfo=CN_TZ),
    )


class TestMigrate:
    def test_fresh_db_migrate_creates_all_tables(self, tmp_path):
        db = tmp_path / "ledger.sqlite3"
        with led.Ledger(db) as ledger:
            applied = ledger.migrate()
            assert applied == led.SCHEMA_VERSION
            assert ledger.schema_version() == led.SCHEMA_VERSION
            conn = ledger.connect()
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        expected = {
            "schema_version", "meter_reading", "meter_change", "building_schedule",
            "past_conclusion", "verdict", "ticket", "receipt", "audit", "model_call",
            "pending_send",
        }
        assert expected <= tables

    def test_migrate_idempotent(self, tmp_path):
        db = tmp_path / "ledger.sqlite3"
        with led.Ledger(db) as ledger:
            ledger.migrate()
            assert ledger.migrate() == 0
            assert ledger.migrate() == 0

    def test_old_db_still_readable_after_migration(self, tmp_path):
        """模拟旧版本库（schema_version=0、无业务表）→ 迁移后仍可写读。"""
        db = tmp_path / "old.sqlite3"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE schema_version (version INTEGER NOT NULL, applied_at TEXT NOT NULL)")
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (0, '2026-01-01T00:00:00')")
        conn.commit()
        conn.close()

        with led.Ledger(db) as ledger:
            assert ledger.schema_version() == 0
            applied = ledger.migrate()
            assert applied == led.SCHEMA_VERSION  # v0 → 逐版补齐到当前
            # 旧库迁移后可正常写读
            ledger.upsert_readings([_reading()])
            rows = ledger.query_readings(meter_id="E-M-201")
            assert len(rows) == 1
            assert rows[0].period == "2026-10"
            # v2 迁移的 state 列与待发队列可用
            assert ledger.query_verdict_state("E-M-201", "2026-10") is None
            ledger.save_verdict(_verdict())
            assert ledger.query_verdict_state("E-M-201", "2026-10") == "pending_review"


class TestReadingRepository:
    def test_write_and_query_by_meter_period(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            ledger.upsert_readings([_reading(), _reading(meter_id="W-201", period_row=17)])
            rows = ledger.query_readings(meter_id="E-M-201", period="2026-10")
            assert len(rows) == 1
            got = rows[0]
            assert got.meter_id == "E-M-201"
            assert got.building_code == "门诊𬭸楼"
            assert got.period_value == 7500.0
            assert got.cum_value == 75000.0
            assert got.source_row == 16
            assert got.flags == ()

    def test_upsert_same_key_does_not_duplicate(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            ledger.upsert_readings([_reading(value=7500.0)])
            ledger.upsert_readings([_reading(value=7600.0)])
            rows = ledger.query_readings(meter_id="E-M-201")
            assert len(rows) == 1
            assert rows[0].period_value == 7600.0

    def test_query_by_building(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            ledger.upsert_readings([_reading(), _reading(meter_id="W-201", period_row=17)])
            rows = ledger.query_readings(building_code="门诊𬭸楼")
            assert len(rows) == 2


class TestReferenceTables:
    def test_meter_change_upsert_and_order(self, tmp_path):
        change = MeterChange(
            meter_id="E-M-201", old_meter_no="OLD-1", new_meter_no="NEW-1",
            change_date=datetime(2026, 9, 15, tzinfo=CN_TZ),
            multiplier_before=1.0, multiplier_after=10.0, reason="到期轮换",
        )
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            assert ledger.upsert_meter_change(change) is True
            # 同业务键再投 → 覆盖更新，不产生第二条
            assert ledger.upsert_meter_change(change) is False
            changes = ledger.query_meter_changes("E-M-201")
            assert len(changes) == 1
            assert changes[0].multiplier_after == 10.0

    def test_building_schedule_upsert(self, tmp_path):
        sched = BuildingSchedule(
            building_code="门诊𬭸楼", day_type="workday",
            window_start="19:00", window_end="07:00", label="夜间",
        )
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            assert ledger.upsert_building_schedule(sched) is True
            assert ledger.upsert_building_schedule(sched) is False
            rows = ledger.query_schedules(building_code="门诊𬭸楼")
            assert len(rows) == 1
            assert rows[0].window_end == "07:00"

    def test_past_conclusion_latest(self, tmp_path):
        old = PastConclusion(
            meter_id="E-M-201", anomaly_type="deviation_high",
            window_start="2026-08-01", conclusion="上次确认为空调面板失灵",
            checked_by="巡检-李某", checked_at=datetime(2026, 8, 5, tzinfo=CN_TZ),
            work_order_no="WO-0001",
        )
        new = PastConclusion(
            meter_id="E-M-201", anomaly_type="deviation_high",
            window_start="2026-09-01", conclusion="上次确认为夜间空调常开",
            checked_by="巡检-李某", checked_at=datetime(2026, 9, 5, tzinfo=CN_TZ),
            work_order_no="WO-0002",
        )
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            assert ledger.latest_conclusion("E-M-201") is None
            ledger.upsert_past_conclusion(old)
            ledger.upsert_past_conclusion(new)
            got = ledger.latest_conclusion("E-M-201", anomaly_type="deviation_high")
            assert got is not None
            assert got.conclusion == "上次确认为夜间空调常开"
            assert got.work_order_no == "WO-0002"


class TestVerdictTicketReceipt:
    def test_verdict_roundtrip(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            vid = ledger.save_verdict(_verdict())
            assert vid > 0
            got = ledger.query_verdict("E-M-201", "2026-10")
            assert got is not None
            assert got.dev_ratio == pytest.approx(0.471)
            assert got.direction == "high"
            assert got.shape == "step_up"
            assert got.outcome == "anomaly"
            assert got.detector_plan == {"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"}
            assert len(got.evidence_rows) == 2
            assert got.evidence_rows[-1].source_row == 16
            assert got.source_row == 16

    def test_verdict_upsert_same_meter_period(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            ledger.save_verdict(_verdict())
            v2 = _verdict()
            ledger.save_verdict(v2)
            pending = ledger.query_pending_review("2026-10")
            assert len(pending) == 1

    def test_ticket_and_receipt_roundtrip(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            tid = ledger.save_ticket(_ticket())
            assert tid > 0
            receipt = Receipt(
                work_order_no="WO-2026-0042",
                idempotency_key="k" * 64,
                status="accepted",
                meter_id="E-M-201",
                period="2026-10",
                anomaly_type="deviation_high",
                request_body='{"title": "x"}',
                ticket_id=tid,
            )
            rid = ledger.save_receipt(receipt)
            assert rid > 0
            got = ledger.query_receipt_by_key("k" * 64)
            assert got is not None
            assert got.work_order_no == "WO-2026-0042"
            receipts = ledger.query_receipts(meter_id="E-M-201", period="2026-10")
            assert len(receipts) == 1

    def test_receipt_unique_key_conflict_upserts(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            r1 = Receipt(work_order_no="WO-1", idempotency_key="key-a", status="accepted",
                         meter_id="E-M-201", period="2026-10")
            r2 = Receipt(work_order_no="WO-1", idempotency_key="key-a", status="accepted",
                         meter_id="E-M-201", period="2026-10")
            ledger.save_receipt(r1)
            ledger.save_receipt(r2)  # 同键重投不报错、不产生第二行
            assert len(ledger.query_receipts()) == 1


class TestAuditAndModelCall:
    def test_audit_roundtrip_and_query(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            ledger.add_audit("system", "verdict_saved", meter_id="E-M-201",
                             period="2026-10", detail={"outcome": "anomaly"})
            ledger.add_audit("confirm:张某", "state_transition", meter_id="E-M-201",
                             period="2026-10", detail={"from": "待核查", "to": "已派单"},
                             reason="人工复核通过")
            records = ledger.query_audit(meter_id="E-M-201", period="2026-10")
            assert len(records) == 2
            assert records[1].actor == "confirm:张某"
            assert records[1].detail["to"] == "已派单"
            assert records[1].reason == "人工复核通过"

    def test_model_call_recorded_without_business_detail(self, tmp_path):
        with led.Ledger(tmp_path / "l.sqlite3") as ledger:
            ledger.migrate()
            ledger.record_model_call(
                purpose="routing", model="qwen2.5-7b", base_url_host="127.0.0.1:8000",
                latency_ms=812, prompt_sha256="p" * 64, response_sha256="r" * 64,
                schema_ok=True, error_code="", fallback_used=False,
            )
            conn = ledger.connect()
            rows = conn.execute("SELECT * FROM model_call").fetchall()
            assert len(rows) == 1
            assert rows[0]["purpose"] == "routing"
            assert rows[0]["fallback_used"] == 0
            # 审计元数据不落业务明细全文：只有 sha256 摘要
            assert "hypothesis" not in str(dict(rows[0]))