"""Task 42 验收：月度节能量核查报表（院办只读知会）。

断言（task.json id 42 steps）：

1. 报表只消费已确认判定：build_monthly_report 源码不含判定内核 / 金标准
   对拍调用（inspect 扫描）；台账空时报表全 0 不报错；normal/abstained
   判定不进报表数字；
2. 节能量标注估算口径：非空时含「估算」「口径」字样且为区间非精确值；
   无法估算时 None + 原因；
3. 上期对比在无上期数据时不报错：previous_comparison=None + 说明；
4. summary_line 含核查进度与重点表计要素。
"""

from __future__ import annotations

import csv
import inspect
import re
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

import energy_detect.reporting.monthly_report as monthly_mod
from energy_detect.ledger import Ledger
from energy_detect.models import CN_TZ, EvidenceRow, Verdict
from energy_detect.reporting.monthly_report import (
    MonthlyReport,
    build_monthly_report,
    export_monthly_report,
)

PERIOD = "2026-10"
PREV = "2026-09"


def _verdict(meter_id: str, period: str = PERIOD, outcome: str = "anomaly", **overrides) -> Verdict:
    base = dict(
        meter_id=meter_id,
        building_code="门诊𬭸楼" if meter_id.endswith("1") else "后勤楼B",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        period=period,
        read_ts=datetime.strptime(f"{period}-15", "%Y-%m-%d").replace(tzinfo=CN_TZ),
        current_value=7500.0,
        baseline_mean=5100.0,
        baseline_periods=("2026-07", "2026-08"),
        dev_ratio=0.471,
        dev_pct=47.1,
        direction="high",
        threshold=0.30,
        detector_name="spectral_residual",
        source_row=16,
        evidence_rows=(EvidenceRow(datetime(2026, 10, 15, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),),
        shape="step",
        outcome=outcome,
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
        confidence="normal",
    )
    base.update(overrides)
    return Verdict(**base)


@pytest.fixture()
def ledger(tmp_path: Path) -> Ledger:
    db = tmp_path / "ledger.sqlite3"
    with Ledger(db) as led:
        led.migrate()
        yield led


def _fill(led: Ledger) -> None:
    """两条 anomaly（一条已派单、一条已结案）+ 一条 known_fault + normal/abstained 各一。"""
    led.save_verdict(_verdict("E-A-101"))
    led.save_verdict(_verdict("E-A-102"))
    led.set_verdict_state("E-A-101", PERIOD, "dispatched")
    led.set_verdict_state("E-A-102", PERIOD, "closed")
    led.save_verdict(_verdict("E-F-202", outcome="known_fault"))
    led.save_verdict(_verdict("E-N-302", outcome="normal"))
    led.save_verdict(_verdict("E-B-303", outcome="abstained", abstain_reason="baseline_insufficient"))


class TestConsumeOnlyConfirmed:
    def test_source_has_no_kernel_or_gold_calls(self):
        """源码扫描：报表模块不调用判定内核与金标准对拍（只消费台账）。"""
        module_src = inspect.getsource(monthly_mod)
        func_src = inspect.getsource(build_monthly_report)
        for token in ("assess_case", "run_gold_matrix", "kernel."):
            assert token not in module_src, f"monthly_report 源码不得出现 {token}"
            assert token not in func_src

    def test_empty_ledger_all_zero_no_error(self, ledger):
        report = build_monthly_report(ledger, PERIOD)
        assert report.anomaly_count == 0
        assert report.meters_affected == 0
        assert report.building_distribution == {}
        assert report.fault_count == 0
        assert report.dispatched_count == 0
        assert report.closed_count == 0
        assert report.energy_saving_estimate is None
        assert report.previous_comparison is None
        assert "核查进度" in report.summary_line

    def test_unconfirmed_outcomes_not_counted(self, ledger):
        _fill(ledger)
        report = build_monthly_report(ledger, PERIOD)
        assert report.anomaly_count == 2          # normal/abstained 不进异常数
        assert report.fault_count == 1            # known_fault 单独计数，不混入异常
        assert report.meters_affected == 2
        assert report.dispatched_count == 2       # dispatched + closed
        assert report.closed_count == 1
        assert report.building_distribution == {"门诊𬭸楼": 1, "后勤楼B": 1}


class TestSavingEstimate:
    def test_estimate_is_range_with_caveat(self, ledger):
        _fill(ledger)
        report = build_monthly_report(ledger, PERIOD)
        est = report.energy_saving_estimate
        assert est is not None
        assert "估算" in est and "口径" in est          # 必须标注估算口径
        assert "–" in est                                # 区间而非精确值
        assert "verdict" in est                          # 数据来源标注
        assert "估算非实测" in est
        # 2 条异常 × |7500-5100| = 4800 → 区间 2400–4800 kWh
        assert "2,400" in est and "4,800" in est

    def test_estimate_none_with_reason_when_not_estimable(self, ledger):
        led = ledger
        led.save_verdict(_verdict("E-A-101", current_value=None, baseline_mean=None))
        report = build_monthly_report(led, PERIOD)
        assert report.energy_saving_estimate is None
        # 无法估算时说明原因（写进三秒说明，不报错）
        assert "无法估算" in report.summary_line or "无可估算" in report.summary_line


class TestPreviousComparison:
    def test_no_previous_period_specified(self, ledger):
        _fill(ledger)
        report = build_monthly_report(ledger, PERIOD)  # previous_period 缺省
        assert report.previous_comparison is None
        assert "未指定上期" in report.summary_line

    def test_previous_period_without_data_no_error(self, ledger):
        _fill(ledger)
        report = build_monthly_report(ledger, PERIOD, previous_period="2020-01")
        assert report.previous_comparison is None
        assert "无上期" in report.summary_line          # None + 说明，不报错

    def test_comparison_with_previous_data(self, ledger):
        _fill(ledger)
        led = ledger
        led.save_verdict(_verdict("E-A-901", period=PREV))
        led.save_verdict(_verdict("E-F-902", period=PREV, outcome="known_fault"))
        report = build_monthly_report(led, PERIOD, previous_period=PREV)
        assert report.previous_comparison is not None
        assert PREV in report.previous_comparison and PERIOD in report.previous_comparison
        assert "增加 1 条" in report.previous_comparison


class TestSummaryAndExport:
    def test_summary_line_has_progress_and_focus_meter(self, ledger):
        _fill(ledger)
        report = build_monthly_report(ledger, PERIOD)
        line = report.summary_line
        assert "核查进度" in line                      # 进度要素
        assert "异常 2 条" in line and "坏表挂账 1 条" in line
        assert "重点表计" in line
        assert "E-A-101" in line or "E-A-102" in line  # 重点表计要素

    def test_export_writes_xlsx_and_csv(self, ledger, tmp_path):
        _fill(ledger)
        report = build_monthly_report(ledger, PERIOD, previous_period=PREV)
        xlsx = export_monthly_report(report, tmp_path)
        assert xlsx.exists() and xlsx.suffix == ".xlsx"
        assert PERIOD in xlsx.name and re.search(r"\d{8}T\d{4}", xlsx.name)
        csv_path = xlsx.with_suffix(".csv")
        assert csv_path.exists()
        with csv_path.open(newline="", encoding="utf-8-sig") as fh:
            rows = list(csv.reader(fh))
        assert rows[0] == ["项目", "内容"]
        body = {r[0]: r[1] for r in rows[1:]}
        assert body["异常条数"] == "2"
        assert body["已派单数"] == "2"
        assert "估算" in body["节能量估算"]
        assert "核查进度" in body["三秒说明"]
        frame = pd.read_excel(xlsx, sheet_name="月度报表")
        assert list(frame.columns) == ["项目", "内容"]

    def test_report_dataclass_shape(self):
        report = MonthlyReport(
            period=PERIOD, anomaly_count=0, meters_affected=0,
            building_distribution={}, fault_count=0, dispatched_count=0,
            closed_count=0, energy_saving_estimate=None,
            previous_comparison=None, summary_line="x",
        )
        assert report.period == PERIOD