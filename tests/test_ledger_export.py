"""Task 41 验收：异常清单 + 坏表挂账清单导出。

三类断言（task.json id 41 steps）：

1. 列名与顺序：ANOMALY_COLUMNS / FAULT_COLUMNS 与导出文件表头逐字一致；
2. 坏表与异常不混表：两个导出文件的表计集合不重叠；
3. 重复导出内容一致：同期间导出两次，csv 数据行逐字节一致、xlsx 数据
   单元格一致；生成时间只进文件名不进内容。
"""

from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from energy_detect.ledger import Ledger
from energy_detect.models import CN_TZ, EvidenceRow, Ticket, Verdict
from energy_detect.reporting.ledger_export import (
    ANOMALY_COLUMNS,
    FAULT_COLUMNS,
    export_anomaly_list,
    export_fault_list,
)

PERIOD = "2026-10"


def _verdict(meter_id: str, outcome: str = "anomaly", **overrides) -> Verdict:
    base = dict(
        meter_id=meter_id,
        building_code="门诊𬭸楼" if outcome == "anomaly" else "后勤楼B",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        period=PERIOD,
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
            EvidenceRow(datetime(2026, 10, 1, 8, 0, tzinfo=CN_TZ), 5100.0, 5100.0, -0.2, 14),
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        flags=("meter_fault",) if outcome == "known_fault" else (),
        shape="step" if outcome == "anomaly" else "",
        outcome=outcome,
        detector_plan=(
            {"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"}
            if outcome == "anomaly" else None
        ),
        confidence="normal",
    )
    base.update(overrides)
    return Verdict(**base)


def _ticket(meter_id: str) -> Ticket:
    return Ticket(
        title=f"{meter_id} {PERIOD} 用电偏高核查",
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        meter_id=meter_id,
        period=PERIOD,
        energy_type="electric",
        window_start="2026-10-05",
        window_end="2026-10-28",
        dev_ratio=0.471,
        direction="high",
        anomaly_type="step_up",
        hypothesis=("疑似夜间空调启停变化",),
        next_checks=("查该楼层夜间空调启停记录",),
        evidence_rows=(
            EvidenceRow(datetime(2026, 10, 31, 8, 0, tzinfo=CN_TZ), 7500.0, 5100.0, 2.4, 16),
        ),
        detector_plan={"detector_name": "spectral_residual", "contamination": 0.1, "source": "kb_default"},
        reported_by="能源管理岗-张某",
        reported_at=datetime(2026, 11, 2, 9, 30, tzinfo=CN_TZ),
    )


@pytest.fixture()
def ledger(tmp_path: Path) -> Ledger:
    """台账夹具：anomaly 判定（一块带核查单、一块不带）+ known_fault 判定。"""
    db = tmp_path / "ledger.sqlite3"
    with Ledger(db) as led:
        led.migrate()
        led.save_verdict(_verdict("E-A-101"))
        led.save_ticket(_ticket("E-A-101"))
        led.save_verdict(_verdict("E-A-102"))  # 无核查单 → 候选原因/next_checks 留空标注
        led.save_verdict(_verdict("E-F-202", outcome="known_fault"))
        # 坏表判定链审计（kernel 口径：action='verdict'，detail.fault_type + reason=命中判据）
        led.add_audit(
            actor="system", action="verdict", meter_id="E-F-202", period=PERIOD,
            detail={"outcome": "known_fault", "fault_type": "constant"},
            reason="末段连续 3 期 period_value 恒为 0（归一化方差 ≈ 0）且非计划停用",
        )
        # 首次命中期推导依据：E-F-202 在更早期间也有一条 known_fault 判定
        earlier = _verdict("E-F-202", outcome="known_fault", period="2026-09")
        led.save_verdict(earlier)
        yield led


def _read_csv(path: Path) -> list[list[str]]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        return list(csv.reader(fh))


def _paired(out_dir: Path, xlsx: Path) -> Path:
    csv_path = xlsx.with_suffix(".csv")
    assert csv_path.exists(), "xlsx 与 csv 必须并排生成"
    return csv_path


# ---------------------------------------------------------------------------
# 1. 列名与顺序逐字一致
# ---------------------------------------------------------------------------


class TestColumns:
    def test_anomaly_header_matches_columns_exactly(self, ledger, tmp_path):
        xlsx = export_anomaly_list(ledger, PERIOD, tmp_path)
        csv_path = _paired(tmp_path, xlsx)
        assert _read_csv(csv_path)[0] == list(ANOMALY_COLUMNS)
        frame = pd.read_excel(xlsx, sheet_name="异常清单")
        assert tuple(frame.columns) == ANOMALY_COLUMNS

    def test_fault_header_matches_columns_exactly(self, ledger, tmp_path):
        xlsx = export_fault_list(ledger, PERIOD, tmp_path)
        csv_path = _paired(tmp_path, xlsx)
        assert _read_csv(csv_path)[0] == list(FAULT_COLUMNS)
        frame = pd.read_excel(xlsx, sheet_name="坏表挂账清单")
        assert tuple(frame.columns) == FAULT_COLUMNS

    def test_anomaly_row_content_from_ledger(self, ledger, tmp_path):
        """行内容只来自台账：ticket 口径 / 无 ticket 标注 / detector_plan 可读串。"""
        xlsx = export_anomaly_list(ledger, PERIOD, tmp_path)
        frame = pd.read_excel(xlsx, sheet_name="异常清单")
        by_meter = {r["表计"]: r for r in frame.to_dict("records")}
        assert set(by_meter) == {"E-A-101", "E-A-102"}  # known_fault 不进异常清单
        a101 = by_meter["E-A-101"]
        assert a101["候选原因"] == "疑似夜间空调启停变化"
        assert a101["next_checks"] == "查该楼层夜间空调启停记录"
        assert a101["窗口起"] == "2026-10-05" and a101["窗口止"] == "2026-10-28"  # ticket 口径
        assert a101["偏离幅度"] == "+47.1%" and a101["方向"] == "偏高"
        assert a101["detector_plan"] == "spectral_residual(0.1, kb_default)"
        assert str(a101["证据行数"]) == "2"  # xlsx 读回可能推断为数值，统一转字符串比对
        a102 = by_meter["E-A-102"]
        # 无 ticket：留空并标注（不伪造候选原因）；窗口从 evidence_rows 首末 ts 推导
        assert a102["候选原因"] == "（无核查单）"
        assert a102["next_checks"] == "（无核查单）"
        assert a102["窗口起"] == "2026-10-01" and a102["窗口止"] == "2026-10-31"

    def test_fault_row_content_from_ledger(self, ledger, tmp_path):
        xlsx = export_fault_list(ledger, PERIOD, tmp_path)
        frame = pd.read_excel(xlsx, sheet_name="坏表挂账清单")
        assert len(frame) == 1
        row = frame.to_dict("records")[0]
        assert row["表计"] == "E-F-202"
        assert row["坏表类型"] == "constant"  # 来自 audit 判定链，不伪造
        assert "恒为" in row["命中判据"]
        assert row["首次命中期"] == "2026-09"  # 该表计 known_fault 最早期间
        assert row["挂账状态"] == "已知异常·挂账"


# ---------------------------------------------------------------------------
# 2. 坏表与异常不混表
# ---------------------------------------------------------------------------


class TestNoMixing:
    def test_meter_sets_do_not_overlap(self, ledger, tmp_path):
        axlsx = export_anomaly_list(ledger, PERIOD, tmp_path)
        fxlsx = export_fault_list(ledger, PERIOD, tmp_path)
        a_meters = {r["表计"] for r in pd.read_excel(axlsx, sheet_name="异常清单").to_dict("records")}
        f_meters = {r["表计"] for r in pd.read_excel(fxlsx, sheet_name="坏表挂账清单").to_dict("records")}
        assert a_meters == {"E-A-101", "E-A-102"}
        assert f_meters == {"E-F-202"}
        assert a_meters & f_meters == set()
        # 列结构也不同（两张独立清单）
        assert tuple(pd.read_excel(axlsx).columns) != tuple(pd.read_excel(fxlsx).columns)


# ---------------------------------------------------------------------------
# 3. 重复导出内容一致（可复现）
# ---------------------------------------------------------------------------


class TestReproducible:
    @pytest.mark.parametrize("exporter", [export_anomaly_list, export_fault_list])
    def test_repeat_export_identical(self, ledger, tmp_path, exporter):
        first_xlsx = exporter(ledger, PERIOD, tmp_path)
        first_csv = _paired(tmp_path, first_xlsx)
        first_bytes = first_csv.read_bytes()
        second_xlsx = exporter(ledger, PERIOD, tmp_path)
        second_csv = _paired(tmp_path, second_xlsx)
        # csv：数据行逐字节一致（同分钟同名覆盖也成立；不同名则内容仍须一致）
        assert second_csv.read_bytes() == first_bytes
        # xlsx：数据单元格一致
        sheet = "异常清单" if exporter is export_anomaly_list else "坏表挂账清单"
        frame1 = pd.read_excel(first_xlsx, sheet_name=sheet)
        frame2 = pd.read_excel(second_xlsx, sheet_name=sheet)
        pd.testing.assert_frame_equal(frame1, frame2)
        # 文件名含期间与生成时间；生成时间只进文件名不进内容
        for path in (first_xlsx, second_xlsx):
            assert PERIOD in path.name
            assert re.search(r"\d{8}T\d{4}", path.name)
        content = second_csv.read_text(encoding="utf-8-sig")
        assert not re.search(r"\d{8}T\d{4}", content)

    def test_empty_period_exports_header_only(self, ledger, tmp_path):
        xlsx = export_anomaly_list(ledger, "2027-01", tmp_path)
        frame = pd.read_excel(xlsx, sheet_name="异常清单")
        assert tuple(frame.columns) == ANOMALY_COLUMNS
        assert len(frame) == 0