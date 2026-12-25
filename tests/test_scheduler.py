"""Task 45 验收：跑批调度 + 单写者锁 + 崩溃恢复 + 托盘常驻。

三类断言（task.json id 45 steps 5）+ 扩展：

1. **桌面与 worker 同批结果一致**：同一份样例数据，直接调
   :func:`~energy_detect.scheduler.run_kernel_batch`（桌面路径）与经
   :meth:`~energy_detect.scheduler.BatchScheduler.trigger_now` 的后台 worker
   线程触发，两次落库的判定逐条一致（meter_id/period/outcome/dev_ratio）；
2. **单写者锁互斥**：第一个实例 acquire 成功；第二个实例（同锁路径）
   acquire 失败并给出明确提示（含持有者 pid）；释放后可再 acquire；
3. **崩溃恢复把中间态标 interrupted**：batch_run 表遗留 status=running 的
   批次 → :func:`~energy_detect.scheduler.recover_interrupted_batches` →
   该批 status=interrupted；completed 批次不动。

扩展：月结日调度判定 / trigger_now 产出 RunSummary 字段齐全 /
托盘气泡「本轮 N 条待确认」计数正确（离屏断言信号与属性，不依赖真实渲染）/
跑批写入走事务（中断不留半套完成态数据，重跑幂等）/ 迁移 v3 幂等且旧库
数据仍可读（参照 test_ledger 的旧库迁移测试模式）。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import date, datetime
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from energy_detect import ledger as led_mod
from energy_detect import scheduler as sched_mod
from energy_detect.config import AppConfig, Schedule
from energy_detect.ledger import SCHEMA_VERSION, Ledger
from energy_detect.models import CN_TZ, EvidenceRow, Verdict
from energy_detect.observability import RunSummary
from energy_detect.scheduler import (
    BatchRunResult,
    BatchScheduler,
    SingleWriterLock,
    WriterLockBusy,
    acquire_single_writer,
    recover_interrupted_batches,
    run_kernel_batch,
)

#: 真实形态样例（task 1 落盘的 GB18030 抄表 csv：18 读数 / 3 拒行 / 9 块表计）
SAMPLE_CSV = Path(__file__).resolve().parent / "samples" / "meter-reading-2026-10.csv"
PERIOD = "2026-10"

#: 样例数据上的固定事实（min_periods=2 时 9 块表计全部出判定；
#: 本期 2026-10 有 9 条读数；E-M-201 偏高 47.1% 为异常候选——
#: 与 task 1 proof / 金标准对拍一致）
EXPECTED_READINGS = 18
EXPECTED_PERIOD_READINGS = 9
EXPECTED_REJECTED = 3
EXPECTED_VERDICTS = 9


def _test_config(closing_day: int = 25, enabled: bool = True) -> AppConfig:
    """测试用调度配置（不读 config.toml，月结日显式给定）。"""
    return AppConfig(schedule=Schedule(enabled=enabled, monthly_closing_day=closing_day))


def _verdict_rows(ledger: Ledger) -> list[tuple]:
    """全量判定行（meter_id, period, outcome, dev_ratio），按 meter_id 排序。"""
    conn = ledger.connect()
    rows = conn.execute(
        "SELECT meter_id, period, outcome, dev_ratio FROM verdict ORDER BY meter_id"
    ).fetchall()
    return [
        (r["meter_id"], r["period"], r["outcome"], round(r["dev_ratio"] or 0.0, 6))
        for r in rows
    ]


def _verdict_count(ledger: Ledger) -> int:
    conn = ledger.connect()
    return int(conn.execute("SELECT COUNT(*) AS c FROM verdict").fetchone()["c"])


def _pending_verdict(meter_id: str, period: str = PERIOD, dev_ratio: float = 0.5) -> Verdict:
    """一条 outcome=anomaly 的判定（save_verdict 映射 state=pending_review）。"""
    return Verdict(
        meter_id=meter_id,
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        period=period,
        read_ts=datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ),
        current_value=7500.0,
        baseline_mean=5000.0,
        baseline_periods=("2026-08", "2026-09"),
        dev_ratio=dev_ratio,
        dev_pct=dev_ratio * 100.0,
        direction="high",
        threshold=0.30,
        detector_name="spectral_residual",
        source_row=16,
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5000.0, 2.4, 16),
        ),
        flags=(),
        shape="step",
        outcome="anomaly",
        detector_plan={
            "detector_name": "spectral_residual",
            "contamination": 0.1,
            "source": "kb_default",
        },
        confidence="normal",
    )


# ===========================================================================
# 一、桌面与 worker 同批结果一致
# ===========================================================================


class TestSameBatchConsistency:
    def test_desktop_and_worker_paths_agree_row_by_row(self, tmp_path):
        # 桌面路径：直接调 run_kernel_batch
        with Ledger(tmp_path / "desktop.sqlite3") as led_d:
            led_d.migrate()
            direct = run_kernel_batch(
                SAMPLE_CSV, ledger=led_d, period=PERIOD,
                min_periods=2, trigger="desktop",
            )
            rows_d = _verdict_rows(led_d)
            direct_status = led_d.query_batch(direct.batch_id)["status"]

        # worker 路径：BatchScheduler.trigger_now（后台 worker 线程执行）
        with Ledger(tmp_path / "worker.sqlite3") as led_w:
            led_w.migrate()
            sch = BatchScheduler(
                ledger=led_w, source=SAMPLE_CSV, min_periods=2,
                config=_test_config(),
            )
            try:
                result = sch.trigger_now(period=PERIOD)
                rows_w = _verdict_rows(led_w)
                worker_status = led_w.query_batch(result.batch_id)["status"]
            finally:
                sch.stop()

        # 逐条一致：meter_id / period / outcome / dev_ratio
        assert rows_d == rows_w
        assert len(rows_d) == EXPECTED_VERDICTS
        # 摘要口径一致（判定分布与读数计数对得上）
        assert direct.summary.verdict_count == result.summary.verdict_count
        assert direct.summary.anomaly_count == result.summary.anomaly_count
        assert direct.summary.normal_count == result.summary.normal_count
        assert direct.summary.abstained_count == result.summary.abstained_count
        assert direct.summary.fault_count == result.summary.fault_count
        assert direct.summary.readings_count == result.summary.readings_count
        assert direct.summary.rejected_rows_count == result.summary.rejected_rows_count
        # 两条路径的批次都落库为 completed（中间态不当完成态的反向确认）
        assert direct_status == "completed"
        assert worker_status == "completed"

    def test_worker_actually_runs_on_background_thread(self, tmp_path):
        with Ledger(tmp_path / "thread.sqlite3") as led:
            led.migrate()
            sch = BatchScheduler(
                ledger=led, source=SAMPLE_CSV, min_periods=2,
                config=_test_config(),
            )
            try:
                result = sch.trigger_now(period=PERIOD)
                # 批次在 worker 线程执行，不在调用线程（主线程）
                assert result.worker_ident != threading.get_ident()
                # 结果存内存：窗口与托盘共享最近批次
                assert sch.last_result is result
                assert sch.last_summary is result.summary
                assert sch.last_error == ""
            finally:
                sch.stop()

    def test_readings_persisted_for_audit_traceback(self, tmp_path):
        # 跑批把入站读数落库：判定可按 source_row 点回抄表源行（台账留痕）
        with Ledger(tmp_path / "persist.sqlite3") as led:
            led.migrate()
            run_kernel_batch(
                SAMPLE_CSV, ledger=led, period=PERIOD, min_periods=2,
            )
            rows = led.query_readings(period=PERIOD)
            assert len(rows) == EXPECTED_PERIOD_READINGS
            assert all(r.source_row > 0 for r in rows)


# ===========================================================================
# 二、单写者锁互斥
# ===========================================================================


class TestSingleWriterLock:
    def test_first_acquire_succeeds_second_fails_with_pid_message(self, tmp_path):
        lock_path = tmp_path / ".writer.lock"
        first = SingleWriterLock(lock_path)
        first.acquire()
        assert first.held is True
        assert lock_path.exists()
        # 锁文件写入 pid + 启动时间
        info = first.holder_info()
        assert info is not None
        assert info["pid"] == os.getpid()
        assert info["started_at"]

        # 第二个实例（同锁路径）acquire 失败，提示明确且含持有者 pid
        second = SingleWriterLock(lock_path)
        with pytest.raises(WriterLockBusy) as excinfo:
            second.acquire()
        message = str(excinfo.value)
        assert "已有实例在运行" in message
        assert f"pid {os.getpid()}" in message
        assert "本实例退出" in message
        assert excinfo.value.pid == os.getpid()
        assert second.held is False

        # 释放后可再 acquire
        first.release()
        assert first.held is False
        assert not lock_path.exists()
        second.acquire()
        assert second.held is True
        second.release()

    def test_stale_lock_from_dead_process_is_reclaimed(self, tmp_path):
        # 死进程留下的锁文件（pid 不存在）→ 新实例可回收抢锁，不永久死锁
        lock_path = tmp_path / ".writer.lock"
        lock_path.write_text(
            json.dumps(
                {
                    "pid": 99999999,
                    "token": "stale",
                    "started_at": "2026-01-01T00:00:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        lock = SingleWriterLock(lock_path)
        lock.acquire()
        assert lock.held is True
        assert lock.holder_info()["pid"] == os.getpid()
        lock.release()

    def test_empty_lock_file_from_crash_is_reclaimed(self, tmp_path):
        # 崩溃半写态（文件存在但为空）→ 同样可回收
        lock_path = tmp_path / ".writer.lock"
        lock_path.write_text("", encoding="utf-8")
        lock = SingleWriterLock(lock_path)
        lock.acquire()
        assert lock.held is True
        lock.release()

    def test_release_only_removes_own_lock(self, tmp_path):
        # token 校验：锁被别的实例重抢后，旧持有者 release 不误删新锁
        lock_path = tmp_path / ".writer.lock"
        first = SingleWriterLock(lock_path)
        first.acquire()
        # 模拟陈旧回收：别的实例抢到了锁
        lock_path.unlink()
        second = SingleWriterLock(lock_path)
        second.acquire()
        first.release()  # first 已不持有文件 → 不动 second 的锁
        assert second.held is True
        assert lock_path.exists()
        second.release()

    def test_context_manager_and_default_path(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ENERGY_DETECT_DATA_DIR", str(tmp_path / "userdata"))
        lock = SingleWriterLock()
        assert lock.path == tmp_path / "userdata" / SingleWriterLock.LOCK_FILENAME
        with SingleWriterLock() as acquired:
            assert acquired.held is True
            assert lock.path.exists()
        assert not lock.path.exists()
        # 便捷入口：抢不到抛 WriterLockBusy
        holder = acquire_single_writer()
        try:
            with pytest.raises(WriterLockBusy):
                acquire_single_writer()
        finally:
            holder.release()


# ===========================================================================
# 三、崩溃恢复把中间态标 interrupted
# ===========================================================================


class TestCrashRecovery:
    def test_running_leftover_marked_interrupted_completed_untouched(self, tmp_path):
        with Ledger(tmp_path / "recover.sqlite3") as led:
            led.migrate()
            # 遗留批次：进程死在 running 态（半跑完）
            led.start_batch("batch-leftover", readings_count=7, trigger="schedule")
            # 完成批次：不得被恢复逻辑翻写
            led.start_batch("batch-done", readings_count=EXPECTED_READINGS, trigger="manual")
            led.finish_batch(
                "batch-done", status="completed",
                readings_count=EXPECTED_READINGS, verdict_count=EXPECTED_VERDICTS,
                summary={"verdict_count": EXPECTED_VERDICTS},
            )

            recovered = recover_interrupted_batches(led)

            assert recovered == ["batch-leftover"]
            leftover = led.query_batch("batch-leftover")
            assert leftover["status"] == "interrupted"
            assert leftover["finished_at"] is not None  # 中断也留终态时间
            # completed 批次不动
            done = led.query_batch("batch-done")
            assert done["status"] == "completed"
            assert done["verdict_count"] == EXPECTED_VERDICTS
            # 每批恢复留一条审计（中断可追）
            audits = led.query_audit(action="batch_interrupted")
            assert len(audits) == 1
            assert audits[0].detail["batch_id"] == "batch-leftover"

            # 重复恢复幂等：已 interrupted 的行不再改写、不再重复审计
            assert recover_interrupted_batches(led) == []
            assert len(led.query_audit(action="batch_interrupted")) == 1

    def test_scheduler_recovers_on_construction(self, tmp_path):
        # 桌面程序启动路径：BatchScheduler 构造即恢复遗留中间态
        with Ledger(tmp_path / "startup.sqlite3") as led:
            led.migrate()
            led.start_batch("batch-orphan", readings_count=3)
            sch = BatchScheduler(ledger=led, source=SAMPLE_CSV, config=_test_config())
            assert sch.recovered_batches == ["batch-orphan"]
            assert led.query_batch("batch-orphan")["status"] == "interrupted"

    def test_interrupted_batch_is_not_treated_as_completed(self, tmp_path):
        # 中间态不当完成态：整批异常 → interrupted，摘要带错误原因，
        # 且 list_batches(status='completed') 查不到它
        with Ledger(tmp_path / "notdone.sqlite3") as led:
            led.migrate()
            with pytest.raises(FileNotFoundError):
                run_kernel_batch(tmp_path / "missing-file.csv", ledger=led, min_periods=2)
            completed = led.list_batches(status="completed")
            interrupted = led.list_batches(status="interrupted")
            assert completed == []
            assert len(interrupted) == 1
            payload = json.loads(interrupted[0]["summary_json"])
            assert "FileNotFoundError" in payload["error"]


# ===========================================================================
# 扩展：月结日调度判定 / RunSummary 字段 / 事务与迁移
# ===========================================================================


class TestScheduleDecision:
    def _scheduler(self, tmp_path, **schedule_kwargs) -> BatchScheduler:
        led = Ledger(tmp_path / "sched.sqlite3")
        led.migrate()
        led.close()
        return BatchScheduler(
            ledger=led, config=_test_config(**schedule_kwargs), auto_recover=False,
        )

    def test_monthly_closing_day_triggers_only_that_day(self, tmp_path):
        sch = self._scheduler(tmp_path, closing_day=25)
        assert sch.should_trigger_today(date(2026, 10, 25)) is True
        assert sch.should_trigger_today(date(2026, 10, 26)) is False
        assert sch.should_trigger_today(date(2026, 11, 25)) is True
        assert sch.should_trigger_today(date(2026, 11, 24)) is False

    def test_disabled_schedule_never_triggers(self, tmp_path):
        sch = self._scheduler(tmp_path, closing_day=25, enabled=False)
        assert sch.should_trigger_today(date(2026, 10, 25)) is False

    def test_closing_day_absent_in_month_never_triggers(self, tmp_path):
        # 配置 31 日：2 月（28/29 天）不触发，3 月 31 日触发——日相等判定天然覆盖
        sch = self._scheduler(tmp_path, closing_day=31)
        assert sch.should_trigger_today(date(2027, 2, 28)) is False
        assert sch.should_trigger_today(date(2027, 3, 31)) is True

    def test_invalid_closing_day_rejected(self, tmp_path):
        for bad_day in (0, -1, 32):
            sch = self._scheduler(tmp_path, closing_day=bad_day)
            assert sch.should_trigger_today(date(2026, 10, 25)) is False


class TestRunSummary:
    def test_trigger_now_summary_fields_complete(self, tmp_path):
        with Ledger(tmp_path / "summary.sqlite3") as led:
            led.migrate()
            sch = BatchScheduler(
                ledger=led, source=SAMPLE_CSV, min_periods=2, config=_test_config(),
            )
            try:
                result = sch.trigger_now(period=PERIOD)
            finally:
                sch.stop()

            summary = result.summary
            assert isinstance(summary, RunSummary)
            assert summary.batch_id == result.batch_id
            assert summary.started_at <= summary.finished_at
            assert summary.duration_s >= 0.0
            # 固定摘要段字段齐全（observability 口径：耗时/判定/拒判/坏表/失败/fallback）
            assert summary.readings_count == EXPECTED_READINGS
            assert summary.rejected_rows_count == EXPECTED_REJECTED
            assert summary.verdict_count == (
                summary.anomaly_count
                + summary.normal_count
                + summary.abstained_count
                + summary.fault_count
            )
            assert summary.verdict_count == EXPECTED_VERDICTS
            assert summary.failed_count == 0
            assert summary.fallback_count >= 0
            assert isinstance(summary.notes, tuple) and summary.notes

            payload = summary.to_dict()
            for key in (
                "batch_id", "started_at", "finished_at", "duration_s",
                "readings_count", "rejected_rows_count", "verdict_count",
                "anomaly_count", "normal_count", "abstained_count",
                "fault_count", "failed_count", "fallback_count", "notes",
            ):
                assert key in payload
            # 一行式渲染含关键数字（能源岗扫一眼）
            assert f"判定 {summary.verdict_count}" in summary.render()

            # 结果存台账：batch_run completed + summary_json 可回读
            row = led.query_batch(result.batch_id)
            assert row is not None
            assert row["status"] == "completed"
            assert row["readings_count"] == EXPECTED_READINGS
            assert row["verdict_count"] == EXPECTED_VERDICTS
            stored = json.loads(row["summary_json"])
            assert stored["verdict_count"] == EXPECTED_VERDICTS
            # 结果存内存：窗口与托盘共享最近批次
            assert sch.last_summary is summary
            assert sch.last_error == ""


class TestBatchTransaction:
    def test_whole_batch_failure_leaves_no_verdicts_and_marks_interrupted(self, tmp_path):
        # 取数失败（文件不存在）：整批异常 → batch_run=interrupted（不是
        # completed 也不是遗留 running），台账里没有任何半套判定数据
        with Ledger(tmp_path / "tx.sqlite3") as led:
            led.migrate()
            with pytest.raises(FileNotFoundError):
                run_kernel_batch(tmp_path / "missing.csv", ledger=led, min_periods=2)
            assert _verdict_count(led) == 0
            assert led.query_pending_review() == []
            batches = led.list_batches()
            assert len(batches) == 1
            assert batches[0]["status"] == "interrupted"

    def test_mid_batch_write_failure_marks_interrupted_rerun_idempotent(
        self, tmp_path, monkeypatch
    ):
        # 跑到第 3 块表计时台账写库抛错：批次标 interrupted（绝不当完成态）；
        # 已提交的判定各自是独立事务，修复后重跑 → completed 且判定表
        # 不翻倍（按 meter_id+period 幂等覆盖，不留半套重复数据）
        state = {"calls": 0, "armed": True}
        real_save = Ledger.save_verdict

        def flaky_save(self, verdict, batch_id=0):
            if state["armed"]:
                state["calls"] += 1
                if state["calls"] == 3:
                    raise RuntimeError("模拟台账写坏")
            return real_save(self, verdict, batch_id)

        monkeypatch.setattr(Ledger, "save_verdict", flaky_save)
        with Ledger(tmp_path / "midfail.sqlite3") as led:
            led.migrate()
            with pytest.raises(RuntimeError):
                run_kernel_batch(
                    SAMPLE_CSV, ledger=led, period=PERIOD, min_periods=2,
                )
            batches = led.list_batches()
            assert len(batches) == 1
            assert batches[0]["status"] == "interrupted"
            # 前 2 块表计的判定已各自事务提交（批次状态如实标中断，
            # UI/托盘不会把它当完成批次）
            assert _verdict_count(led) == 2

            # 修复后重跑：解除写坏开关 → completed + 幂等覆盖
            #（verdict 表仍是 9 行，不翻倍）
            state["armed"] = False
            result = run_kernel_batch(
                SAMPLE_CSV, ledger=led, period=PERIOD, min_periods=2,
            )
            assert result.summary.verdict_count == EXPECTED_VERDICTS
            assert _verdict_count(led) == EXPECTED_VERDICTS
            assert led.query_batch(result.batch_id)["status"] == "completed"

    def test_per_meter_failure_does_not_break_whole_batch(self, tmp_path):
        # 单表计检测失败不中断整批（plan.md 失败恢复纪律）：
        # 一块表计抛错 → 计入 failures 与 failed_count，其余照常落库
        real_assess = sched_mod.assess_case

        def boom_on_one(readings, **kwargs):
            if readings and readings[0].meter_id == "E-L-102":
                raise ValueError("模拟单表计检测失败")
            return real_assess(readings, **kwargs)

        with Ledger(tmp_path / "meterfail.sqlite3") as led:
            led.migrate()
            with mock.patch.object(sched_mod, "assess_case", side_effect=boom_on_one):
                result = run_kernel_batch(
                    SAMPLE_CSV, ledger=led, period=PERIOD, min_periods=2,
                )
            assert result.summary.failed_count == 1
            assert result.failures and result.failures[0][0] == "E-L-102"
            assert result.summary.verdict_count == EXPECTED_VERDICTS - 1
            assert led.query_batch(result.batch_id)["status"] == "completed"


class TestMigrationV3:
    @staticmethod
    def _build_v2_db(path: Path) -> None:
        """手工造一个 version=2 的旧库（迁移 1+2 + 一行既有数据）。"""
        conn = sqlite3.connect(str(path))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_version "
            "(version INTEGER NOT NULL, applied_at TEXT NOT NULL)"
        )
        for version in (1, 2):
            for stmt in (s.strip() for s in led_mod._MIGRATIONS[version].split(";")):
                if stmt:
                    conn.execute(stmt)
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) VALUES (?, ?)",
                (version, "2026-01-01T00:00:00+08:00"),
            )
        conn.execute(
            "INSERT INTO meter_reading "
            "(meter_id, building_code, dept_code, energy_type, unit, read_ts, "
            " period, cum_value, period_value) "
            "VALUES ('E-M-201', '门诊𬭸楼', 'KF-01', 'electric', 'kWh', "
            "        '2026-10-31T08:00:00+08:00', '2026-10', 75000.0, 7500.0)"
        )
        conn.commit()
        conn.close()

    def test_old_v2_db_migrates_to_v3_with_data_readable(self, tmp_path):
        db = tmp_path / "v2.sqlite3"
        self._build_v2_db(db)
        with led_mod.Ledger(db) as ledger:
            assert ledger.schema_version() == 2
            applied = ledger.migrate()
            assert applied == 1  # 只补 v2→v3 这一版
            assert ledger.schema_version() == SCHEMA_VERSION == 3
            # 既有数据仍可读
            rows = ledger.query_readings(meter_id="E-M-201")
            assert len(rows) == 1
            assert rows[0].period == "2026-10"
            assert rows[0].period_value == 7500.0
            # v3 新表可用
            ledger.start_batch("batch-v3", readings_count=1)
            assert ledger.query_batch("batch-v3")["status"] == "running"
            ledger.finish_batch("batch-v3", status="completed", verdict_count=0)
            assert ledger.query_batch("batch-v3")["status"] == "completed"
            # 迁移幂等：再 migrate 不重复应用
            assert ledger.migrate() == 0
            assert ledger.schema_version() == 3

    def test_fresh_db_has_batch_run_table(self, tmp_path):
        with led_mod.Ledger(tmp_path / "fresh.sqlite3") as ledger:
            assert ledger.migrate() == SCHEMA_VERSION
            conn = ledger.connect()
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            assert "batch_run" in tables
            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(batch_run)").fetchall()
            }
            # task 规定字段：batch_id/started_at/finished_at/status/
            # readings_count/verdict_count/summary_json
            assert columns == {
                "batch_id", "started_at", "finished_at", "status",
                "readings_count", "verdict_count", "summary_json",
            }


# ===========================================================================
# 扩展：托盘气泡「本轮 N 条待确认」（离屏：信号/属性断言，不依赖真实渲染）
# ===========================================================================


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


class TestTray:
    def test_bubble_counts_pending_review_for_period(self, qapp, tmp_path):
        from energy_detect.ui.tray import TrayIcon

        with Ledger(tmp_path / "bubble.sqlite3") as led:
            led.migrate()
            led.save_verdict(_pending_verdict("E-M-201"))
            led.save_verdict(_pending_verdict("E-M-203"))
            # 其他期间的待确认不计入「本轮」
            led.save_verdict(_pending_verdict("W-201", period="2026-09"))

            tray = TrayIcon(ledger=led)
            notified: list[int] = []
            tray.batch_notified.connect(notified.append)

            count = tray.refresh_pending(period=PERIOD)

            assert count == 2
            assert tray.pending_count == 2
            assert tray.badge_count == 2
            assert tray.last_bubble_body == "本轮 2 条待确认"
            assert notified == [2]  # 信号发出，离屏可断言

    def test_notify_batch_finished_uses_result_period(self, qapp, tmp_path):
        from energy_detect.ui.tray import TrayIcon

        with Ledger(tmp_path / "notify.sqlite3") as led:
            led.migrate()
            led.save_verdict(_pending_verdict("E-M-201"))
            led.save_verdict(_pending_verdict("E-M-203"))
            led.save_verdict(_pending_verdict("W-201", period="2026-09"))

            tray = TrayIcon(ledger=led)
            result = BatchRunResult(
                batch_id="batch-x",
                summary=RunSummary(
                    batch_id="batch-x",
                    started_at=datetime.now(CN_TZ),
                    finished_at=datetime.now(CN_TZ),
                    duration_s=1.0,
                ),
                period=PERIOD,
            )
            count = tray.notify_batch_finished(result)
            assert count == 2
            assert tray.last_bubble_body == "本轮 2 条待确认"

    def test_notify_batch_failed_surfaces_error(self, qapp, tmp_path):
        from energy_detect.ui.tray import TrayIcon

        class FailedScheduler:
            ledger = None
            last_error = "FileNotFoundError: 抄表文件不存在：missing.csv"

            def stop(self):
                pass

        tray = TrayIcon(scheduler=FailedScheduler())
        failures: list[str] = []
        tray.batch_failed.connect(failures.append)
        tray.notify_batch_finished(None)
        assert len(failures) == 1
        assert "抄表文件不存在" in failures[0]
        assert "跑批失败" in tray.last_bubble_body

    def test_menu_actions_wired_to_real_behaviors(self, qapp, tmp_path):
        from energy_detect.ui.main_window import MainWindow
        from energy_detect.ui.tray import TrayIcon

        class RecordingScheduler:
            def __init__(self):
                self.calls: list[dict] = []
                self.ledger = None
                self.last_error = ""
                self.stopped = False

            def trigger_now(self, **kwargs):
                self.calls.append(kwargs)
                return None

            def stop(self):
                self.stopped = True

        scheduler = RecordingScheduler()
        window = MainWindow()
        tray = TrayIcon(scheduler=scheduler, window=window)
        try:
            # 右键菜单三项：立即跑批 / 打开主屏 / 退出
            assert list(tray.menu_actions()) == ["立即跑批", "打开主屏", "退出"]
            texts = [a.text() for a in tray.tray_menu.actions() if a.text()]
            assert texts == ["立即跑批", "打开主屏", "退出"]

            # 立即跑批 → scheduler.trigger_now(wait=False)（后台跑批）
            tray.action_run_batch.trigger()
            assert scheduler.calls == [{"wait": False, "trigger": "manual"}]
            assert "已触发后台跑批" in tray.last_bubble_body

            # 打开主屏 → MainWindow.show() 唤起
            tray.action_open_main.trigger()
            assert window.isVisible() is True
        finally:
            window.close()
            window.deleteLater()

    def test_badge_drawn_on_tray_and_window_icon(self, qapp, tmp_path):
        from energy_detect.ui.main_window import MainWindow
        from energy_detect.ui.tray import TrayIcon

        with Ledger(tmp_path / "badge.sqlite3") as led:
            led.migrate()
            led.save_verdict(_pending_verdict("E-M-201"))
            window = MainWindow()
            tray = TrayIcon(window=window, ledger=led)
            try:
                tray.refresh_pending(period=PERIOD)
                # 角标：窗口任务栏图标数字（offscreen 下用属性断言）
                assert tray.badge_count == 1
                assert window.property("taskbarBadgeCount") == 1
                assert not window.windowIcon().isNull()
                assert not tray.icon().isNull()  # 托盘图标也带角标
            finally:
                window.close()
                window.deleteLater()

    def test_tray_icon_is_static_svg_not_emoji(self, qapp, tmp_path):
        # 图标纪律：托盘/菜单图标走 ui/icons.py 静态子集，源码禁 emoji
        from energy_detect.ui import icons
        from energy_detect.ui.tray import TRAY_ICON_NAME, TrayIcon

        tray = TrayIcon()
        for name in ("refresh", "arrow_forward", "close", TRAY_ICON_NAME):
            assert name in icons.icon_names()
        source = (Path(icons.__file__).resolve().parent / "tray.py").read_text(
            encoding="utf-8"
        )
        emoji_re = re.compile(
            "[\U0001F300-\U0001FAFF\U00002600-\U000027BF"
            "\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
        )
        assert not emoji_re.findall(source), "tray.py 不得用 emoji 当图标"
        assert "icon_pixmap" in source  # 图标取自静态 SVG 子集渲染