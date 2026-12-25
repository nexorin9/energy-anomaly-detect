"""竖切段回归测试：真实形态抄表 → 带依据的判定 → 落盘产物。

覆盖 Task 1 的主路径：
抄表 xlsx（含两行表头 / 合并单元格 / 生僻字楼栋 / GB18030 兄弟文件）→
归一化 MeterReading → 按表计分组算本期 vs 往期均值偏离 → 判定落 csv。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from energy_detect.batch import (
    STATE_ABSTAIN,
    STATE_CANDIDATE,
    STATE_NORMAL,
    run_batch,
)
from energy_detect.ingest.file_adapter import (
    EncodingError,
    FileFormatError,
    detect_encoding,
    read_meter_readings,
)

SAMPLES = Path(__file__).parent / "samples"
XLSX = SAMPLES / "meter-reading-2026-10.xlsx"
CSV_GB18030 = SAMPLES / "meter-reading-2026-10.csv"


def test_reads_xlsx_with_real_shape() -> None:
    result = read_meter_readings(XLSX)
    assert result.encoding.startswith("xlsx")
    assert result.header_row == 3, "两行表头下字段名行应在第 3 行"
    assert result.data_start_row == 4
    # 22 行数据 - 3 行脏数据（文本值 / 空值 / 汇总行）
    assert len(result.readings) == 18
    assert len(result.rejected_rows) == 3


def test_merged_building_cells_are_filled_down() -> None:
    """楼栋分组是纵向合并单元格，不向下填充就会丢掉楼栋归属。"""
    result = read_meter_readings(XLSX)
    buildings = {r.meter_id: r.building_code for r in result.readings}
    assert buildings["E-L-102"] == "住院部䶮楼"
    assert buildings["W-201"] == "住院部䶮楼"
    assert buildings["E-M-201"] == "门诊𬭸楼"
    assert buildings["E-P-301"] == "动力中心"
    assert buildings["W-P-302"] == "动力中心"


def test_rare_building_names_survive_roundtrip() -> None:
    """``䶮`` 在 GBK 下不可编码，``𬭸`` 需四字节 GB18030。"""
    result = read_meter_readings(XLSX)
    names = {r.building_code for r in result.readings}
    assert "住院部䶮楼" in names
    assert "门诊𬭸楼" in names
    assert "䶮".encode("gb18030")
    with pytest.raises(UnicodeEncodeError):
        "䶮".encode("gbk")


def test_units_are_normalised_and_multiplier_falls_back() -> None:
    result = read_meter_readings(XLSX)
    by_id = {r.meter_id: r for r in result.readings}
    assert by_id["E-L-101"].energy_type == "electric"
    assert by_id["E-L-101"].unit == "kWh"
    assert by_id["W-201"].energy_type == "water"
    assert by_id["W-201"].unit == "m3"
    # 倍率列缺失时按 1 并标 metric_unset
    assert by_id["E-L-101"].multiplier == 1.0
    assert "metric_unset" in by_id["E-L-101"].flags
    assert by_id["E-L-102"].multiplier == 1.0
    assert "metric_unset" not in by_id["E-L-102"].flags


def test_dirty_rows_are_rejected_with_source_row() -> None:
    result = read_meter_readings(XLSX)
    rejected = {r.source_row: r.reason for r in result.rejected_rows}
    assert len(rejected) == 3
    assert "待核" in rejected[22]
    assert "汇总行" in rejected[24]
    assert "均为空" in rejected[23]


def test_source_row_points_back_to_the_sheet() -> None:
    """每条读数的 source_row 必须能点回抄表原表的行。"""
    from openpyxl import load_workbook

    wb = load_workbook(XLSX, data_only=True)
    ws = wb.worksheets[0]
    try:
        for reading in read_meter_readings(XLSX).readings:
            cell = ws.cell(row=reading.source_row, column=3).value
            assert cell == reading.meter_id, f"第 {reading.source_row} 行表计编号对不上"
    finally:
        wb.close()


def test_gb18030_csv_yields_identical_readings() -> None:
    """GB18030 兄弟文件与 xlsx 同源，产出同一个内部结构。"""
    xlsx_result = read_meter_readings(XLSX)
    csv_result = read_meter_readings(CSV_GB18030)
    assert csv_result.encoding == "gb18030"

    def key(r):
        return (r.meter_id, r.period, r.period_value, r.building_code, r.unit)

    assert sorted(map(key, xlsx_result.readings)) == sorted(map(key, csv_result.readings))


def test_encoding_detection_rejects_unknown_bytes() -> None:
    with pytest.raises(EncodingError):
        detect_encoding(b"\xff\xfe\x00\x81\x40\x81")


def test_missing_required_column_raises_explicit_error() -> None:
    bad = Path(__file__).parent / "samples" / "_bad_columns.csv"
    bad.write_text("楼栋,科室,表计编号\n住院部,住院部一区,E-1\n", encoding="utf-8")
    try:
        with pytest.raises(FileFormatError) as excinfo:
            read_meter_readings(bad)
        assert "缺少必需列" in str(excinfo.value)
    finally:
        bad.unlink()


def test_batch_produces_verdict_with_evidence_and_source_row(tmp_path: Path) -> None:
    out = tmp_path / "verdicts.csv"
    result = run_batch(source=XLSX, out_path=out)

    assert out.exists()
    assert result.written_rows == 9

    candidates = result.candidates
    assert len(candidates) == 2
    states = {a.meter_id: a.state for a in result.assessments}
    assert states["E-M-201"] == STATE_CANDIDATE
    assert states["E-M-203"] == STATE_CANDIDATE
    assert states["E-L-101"] == STATE_NORMAL
    assert states["E-P-303"] == STATE_ABSTAIN

    high = next(a for a in candidates if a.meter_id == "E-M-201")
    assert high.verdict is not None
    assert high.verdict.direction == "high"
    assert high.verdict.dev_ratio == pytest.approx(0.4706, abs=1e-3)
    assert high.verdict.source_row == 16
    assert high.verdict.evidence_count == 3, "证据行应含往期两期 + 本期"
    assert high.verdict.baseline_periods == ("2026-08", "2026-09")

    low = next(a for a in candidates if a.meter_id == "E-M-203")
    assert low.verdict is not None
    assert low.verdict.direction == "low"
    assert low.verdict.dev_ratio < 0

    # 不可判定必须给出原因，不得以「异常」冒充
    abstained = {a.meter_id: a.abstain_reason for a in result.abstained}
    assert "基线不足" in abstained["E-P-303"]


def test_verdicts_csv_contains_source_row_and_evidence(tmp_path: Path) -> None:
    out = tmp_path / "verdicts.csv"
    run_batch(source=XLSX, out_path=out)
    with out.open(encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows, "判定清单不得为空"
    assert all(int(r["source_row"]) > 0 for r in rows), "每行都要带可点回的源行号"
    flagged = [r for r in rows if r["state"] == STATE_CANDIDATE]
    assert flagged
    for row in flagged:
        assert row["meter_id"]
        assert row["direction"] in ("high", "low")
        assert abs(float(row["dev_ratio"])) >= float(row["threshold"])
        assert int(row["evidence_rows"]) > 0


def test_batch_is_reproducible(tmp_path: Path) -> None:
    """同输入两次跑批，产物逐行一致（可复现）。"""
    first = tmp_path / "a.csv"
    second = tmp_path / "b.csv"
    run_batch(source=XLSX, out_path=first)
    run_batch(source=XLSX, out_path=second)
    assert first.read_bytes() == second.read_bytes()
