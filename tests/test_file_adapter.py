"""文件投递 adapter 测试（Task 6）。

覆盖 spec.md「取数形态清单 · 文件投递」的七类真实形态：GB18030 生僻字楼栋名、
跨两行表头、合并单元格、单位混用、倍率列缺失、空值行、脏行；并断言每条读数的
``source_row`` 与 xlsx 实际行号一致、被拒行能按 ``source_row`` 点回原表。

夹具：能复用 ``tests/samples/meter-reading-2026-10.xlsx`` 的直接复用；其余用
openpyxl 在 ``tmp_path`` 现场构造。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from energy_detect.ingest.base import (
    CHANNEL_FILE,
    EncodingError,
    FileFormatError,
    FetchResult,
    IngestError,
    MeterReadingAdapter,
    MissingColumnError,
)
from energy_detect.ingest.file_adapter import (
    FileMeterReadingAdapter,
    detect_encoding,
    group_by_meter,
    read_meter_readings,
)

SAMPLES = Path(__file__).parent / "samples"
REAL_XLSX = SAMPLES / "meter-reading-2026-10.xlsx"
REAL_CSV_GB18030 = SAMPLES / "meter-reading-2026-10.csv"

# 标准两行表头列序（A-K），与动力科真实抄表表一致
HEADERS_LINE1 = ["楼栋", "科室", "表计编号", "表计型号", "抄表读数", None, None, "倍率", "抄表状态", "抄表人", "抄表日期"]
HEADERS_LINE2 = [None, None, None, None, "表底读数", "本期用量", "单位", None, None, None, None]
HEADER_MERGES = ["A1:K1", "A2:A3", "B2:B3", "C2:C3", "D2:D3", "E2:G2", "H2:H3", "I2:I3", "J2:J3", "K2:K3"]


def build_workbook(path: Path, data_rows: list[list], merges: list[str], *, title: str = "分项用能抄表记录") -> None:
    """现场构造一份「标题行 + 跨两行表头 + 数据行」的抄表 xlsx。"""
    wb = Workbook()
    ws = wb.active
    ws.append([title])
    ws.append(HEADERS_LINE1)
    ws.append(HEADERS_LINE2)
    for row in data_rows:
        ws.append(row)
    for rng in merges:
        ws.merge_cells(rng)
    wb.save(path)
    wb.close()


def standard_data_rows() -> list[list]:
    """6 条干净读数（期间 2026-10，物理行 4-9），楼栋纵向合并、单位混用、末行倍率缺失。"""
    import datetime as _dt

    d = _dt.datetime(2026, 10, 31)
    return [
        ["住院部䶮楼", "住院部一区", "E-CF-101", "DT862", 10100, 320, "kWh", 1, "正常", "张伟", d],
        [None, "住院部一区", "W-CF-201", "IC卡", 8200.5, 145, "m3", 1, "正常", "李静", d],
        ["门诊𬭸楼", "门诊大厅", "E-CF-102", "DT862", 23300, 750, "kWh", 2, "正常", "王芳", d],
        [None, "门诊大厅", "S-CF-301", "DT135", 4560.25, 88.5, "t", 1, "故障", "赵强", d],
        ["动力中心", "动力科", "E-CF-103", "DT862", 9900, 0, "kWh", 1, "停用", "张伟", d],
        [None, "动力科", "W-CF-202", "IC卡", 1200, 36, "m3", None, "正常", "李静", d],
    ]


STANDARD_MERGES = ["A4:A5", "A6:A7", "A8:A9"] + HEADER_MERGES


# ---------------------------------------------------------------------------
# 1. 跨两行表头 + 合并单元格 + source_row 点回
# ---------------------------------------------------------------------------


def test_two_row_header_and_source_row_points_back(tmp_path: Path) -> None:
    xlsx = tmp_path / "cf.xlsx"
    build_workbook(xlsx, standard_data_rows(), STANDARD_MERGES)

    result = read_meter_readings(xlsx)
    assert result.header_row == 3, "字段名行应在第 3 行"
    assert result.data_start_row == 4
    assert result.channel == CHANNEL_FILE

    # 每条读数的 source_row 必须等于表计编号所在的物理行号
    wb = load_workbook(xlsx, data_only=True)
    ws = wb.worksheets[0]
    try:
        expected_rows = {r[2]: 4 + i for i, r in enumerate(standard_data_rows())}
        for reading in result.readings:
            assert reading.source_row == expected_rows[reading.meter_id]
            cell = ws.cell(row=reading.source_row, column=3).value
            assert cell == reading.meter_id, f"第 {reading.source_row} 行表计编号对不上"
    finally:
        wb.close()


def test_merged_building_cells_are_filled_down(tmp_path: Path) -> None:
    """楼栋分组是纵向合并单元格，不向下填充就会丢掉楼栋归属。"""
    xlsx = tmp_path / "cf.xlsx"
    build_workbook(xlsx, standard_data_rows(), STANDARD_MERGES)

    result = read_meter_readings(xlsx)
    buildings = {r.meter_id: r.building_code for r in result.readings}
    assert buildings["E-CF-101"] == "住院部䶮楼"
    assert buildings["W-CF-201"] == "住院部䶮楼", "合并区第二行应被下填"
    assert buildings["E-CF-102"] == "门诊𬭸楼"
    assert buildings["S-CF-301"] == "门诊𬭸楼"
    assert buildings["E-CF-103"] == "动力中心"
    assert buildings["W-CF-202"] == "动力中心"


def test_rare_building_names_survive(tmp_path: Path) -> None:
    """``䶮`` / ``𬭸`` 等生僻字楼栋名在 GB18030 下也要原样保留。"""
    xlsx = tmp_path / "cf.xlsx"
    build_workbook(xlsx, standard_data_rows(), STANDARD_MERGES)
    result = read_meter_readings(xlsx)
    names = {r.building_code for r in result.readings}
    assert "住院部䶮楼" in names
    assert "门诊𬭸楼" in names


# ---------------------------------------------------------------------------
# 2. 单位混用归一 + 倍率缺失标 metric_unset
# ---------------------------------------------------------------------------


def test_units_are_normalised(tmp_path: Path) -> None:
    xlsx = tmp_path / "cf.xlsx"
    build_workbook(xlsx, standard_data_rows(), STANDARD_MERGES)
    by_id = {r.meter_id: r for r in read_meter_readings(xlsx).readings}
    assert by_id["E-CF-101"].energy_type == "electric"
    assert by_id["E-CF-101"].unit == "kWh"
    assert by_id["W-CF-201"].energy_type == "water"
    assert by_id["W-CF-201"].unit == "m3"
    assert by_id["S-CF-301"].energy_type == "steam"
    assert by_id["S-CF-301"].unit == "t"


def test_missing_multiplier_cell_marks_metric_unset(tmp_path: Path) -> None:
    xlsx = tmp_path / "cf.xlsx"
    build_workbook(xlsx, standard_data_rows(), STANDARD_MERGES)
    by_id = {r.meter_id: r for r in read_meter_readings(xlsx).readings}
    assert by_id["W-CF-202"].multiplier == 1.0
    assert "metric_unset" in by_id["W-CF-202"].flags
    assert by_id["E-CF-101"].multiplier == 1.0
    assert "metric_unset" not in by_id["E-CF-101"].flags
    assert by_id["E-CF-102"].multiplier == 2.0


def test_missing_multiplier_column_marks_every_row(tmp_path: Path) -> None:
    """整列倍率缺失：所有读数按 1 并标 metric_unset。"""
    import datetime as _dt

    d = _dt.datetime(2026, 10, 31)
    # 去掉 H 列（倍率）：列序变为 A-G + I-K 前移
    rows = [
        ["住院部楼", "一区", "E-1", "DT862", 100, 20, "kWh", "正常", "张伟", d],
        ["住院部楼", "一区", "E-2", "DT862", 200, 30, "kWh", "正常", "李静", d],
    ]
    wb = Workbook()
    ws = wb.active
    ws.append(["抄表记录"])
    ws.append(["楼栋", "科室", "表计编号", "表计型号", "表底读数", "本期用量", "单位", "抄表状态", "抄表人", "抄表日期"])
    for row in rows:
        ws.append(row)
    xlsx = tmp_path / "no_mult.xlsx"
    wb.save(xlsx)
    wb.close()

    result = read_meter_readings(xlsx)
    assert len(result.readings) == 2
    for reading in result.readings:
        assert reading.multiplier == 1.0
        assert "metric_unset" in reading.flags


# ---------------------------------------------------------------------------
# 3. 空值行 / 脏行 / 汇总行 → rejected_rows，可按 source_row 点回
# ---------------------------------------------------------------------------


def test_dirty_and_empty_rows_rejected_with_source_row(tmp_path: Path) -> None:
    import datetime as _dt

    d = _dt.datetime(2026, 10, 31)
    data_rows = [
        ["住院部楼", "一区", "E-1", "DT862", 100, 20, "kWh", 1, "正常", "张伟", d],  # 行 4 干净
        ["住院部楼", "一区", "待核表", "DT862", "待核", 20, "kWh", 1, "正常", "张伟", d],  # 行 5 文本值脏行
        ["住院部楼", "一区", None, "DT862", None, None, "kWh", 1, "正常", "张伟", d],  # 行 6 表计编号+读数全空
        ["住院部楼", "一区", "合计", "—", 999, 999, "kWh", 1, "正常", "张伟", d],  # 行 7 汇总行
        ["住院部楼", "一区", "E-2", "DT862", 300, 40, "kWh", 1, "正常", "李静", d],  # 行 8 干净
    ]
    xlsx = tmp_path / "dirty.xlsx"
    build_workbook(xlsx, data_rows, ["A4:A8"] + HEADER_MERGES)

    result = read_meter_readings(xlsx)
    assert len(result.readings) == 2, "只保留两条明细读数"
    assert {r.meter_id for r in result.readings} == {"E-1", "E-2"}

    rejected = {rj.source_row: rj for rj in result.rejected_rows}
    assert set(rejected) == {5, 6, 7}
    assert "待核" in rejected[5].reason or "无法解析" in rejected[5].reason
    assert "表计编号为空" in rejected[6].reason
    assert "汇总行" in rejected[7].reason

    # 被拒行能按 source_row 点回原表：该行 C 列即原始表计编号（或空）
    wb = load_workbook(xlsx, data_only=True)
    ws = wb.worksheets[0]
    try:
        assert ws.cell(row=5, column=3).value == "待核表"
        assert ws.cell(row=7, column=3).value == "合计"
        for rj in result.rejected_rows:
            assert rj.source_row >= result.data_start_row
            assert rj.raw, "被拒行必须带原始文本以便核对"
    finally:
        wb.close()


def test_all_empty_row_is_skipped_not_rejected(tmp_path: Path) -> None:
    import datetime as _dt

    d = _dt.datetime(2026, 10, 31)
    data_rows = [
        ["住院部楼", "一区", "E-1", "DT862", 100, 20, "kWh", 1, "正常", "张伟", d],
        [None, None, None, None, None, None, None, None, None, None, None],  # 全空行：跳过
        ["住院部楼", "一区", "E-2", "DT862", 200, 30, "kWh", 1, "正常", "李静", d],
    ]
    xlsx = tmp_path / "empty.xlsx"
    # 不对楼栋列做合并，确保全空行在填充后仍为空、被跳过而非计入被拒行
    build_workbook(xlsx, data_rows, HEADER_MERGES)
    result = read_meter_readings(xlsx)
    assert len(result.readings) == 2
    assert result.rejected_rows == (), "全空行应被跳过而非计入被拒行"


# ---------------------------------------------------------------------------
# 4. 编码探测：GB18030 生僻字 / 未知编码显式报错（含文件名）
# ---------------------------------------------------------------------------


def test_gb18030_csv_rare_building_name() -> None:
    result = read_meter_readings(REAL_CSV_GB18030)
    assert result.encoding == "gb18030"
    names = {r.building_code for r in result.readings}
    assert "住院部䶮楼" in names
    assert "门诊𬭸楼" in names


def test_detect_encoding_order_and_unknown_bytes() -> None:
    assert detect_encoding("住院部".encode("utf-8-sig")) == "utf-8-sig"
    assert detect_encoding("住院部䶮楼".encode("gb18030")) == "gb18030"
    with pytest.raises(EncodingError):
        detect_encoding(b"\xff\xfe\x00\x81\x40\x81")


def test_unknown_encoding_error_names_the_file(tmp_path: Path) -> None:
    bad = tmp_path / "坏抄表.csv"
    bad.write_bytes(b"\xff\xfe\x00\x81\x40\x81")
    with pytest.raises(EncodingError) as excinfo:
        read_meter_readings(bad)
    assert excinfo.value.error_code == "INGEST_ENCODING"
    assert "坏抄表.csv" in str(excinfo.value), "编码报错必须指出文件名"


# ---------------------------------------------------------------------------
# 5. 缺列显式 MissingColumnError（带列名），且兼容 FileFormatError
# ---------------------------------------------------------------------------


def test_missing_required_column_raises_with_column_names(tmp_path: Path) -> None:
    bad = tmp_path / "缺列.csv"
    bad.write_text("楼栋,科室,表计编号\n住院部,住院部一区,E-1\n", encoding="utf-8")
    with pytest.raises(MissingColumnError) as excinfo:
        read_meter_readings(bad)
    assert excinfo.value.error_code == "INGEST_MISSING_COLUMN"
    text = str(excinfo.value)
    assert "缺少必需列" in text
    # 点名列：cum_value / period_value / unit / read_ts 均缺
    for col in ("cum_value", "period_value", "unit", "read_ts"):
        assert col in text


def test_missing_column_also_catchable_as_file_format_error(tmp_path: Path) -> None:
    bad = tmp_path / "缺列.csv"
    bad.write_text("楼栋,科室,表计编号\n住院部,住院部一区,E-1\n", encoding="utf-8")
    with pytest.raises(FileFormatError):
        read_meter_readings(bad)


def test_unsupported_suffix_raises_file_format_error(tmp_path: Path) -> None:
    bad = tmp_path / "抄表.txt"
    bad.write_text("whatever", encoding="utf-8")
    with pytest.raises(FileFormatError) as excinfo:
        read_meter_readings(bad)
    assert "不支持" in str(excinfo.value)


def test_missing_file_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_meter_readings(tmp_path / "不存在.xlsx")


# ---------------------------------------------------------------------------
# 6. adapter 协议：fetch(period, building_code) 过滤 + 通道标记
# ---------------------------------------------------------------------------


def test_adapter_implements_protocol_and_filters() -> None:
    adapter = FileMeterReadingAdapter(REAL_XLSX)
    assert isinstance(adapter, MeterReadingAdapter)
    assert adapter.channel == CHANNEL_FILE

    all_result = adapter.fetch("")  # 空期间 → 不过滤
    assert isinstance(all_result, FetchResult)
    assert len(all_result.readings) == 18

    sep = adapter.fetch("2026-09")
    assert len(sep.readings) == 5, "2026-09 应有 5 条"
    assert all(r.period == "2026-09" for r in sep.readings)

    oct_power = adapter.fetch("2026-10", building_code="动力中心")
    assert len(oct_power.readings) == 3
    assert all(r.building_code == "动力中心" for r in oct_power.readings)
    assert oct_power.channel == CHANNEL_FILE


def test_adapter_rejected_rows_preserved_on_filter() -> None:
    """按期间过滤只影响 readings，rejected_rows 全量保留以便核对。"""
    adapter = FileMeterReadingAdapter(REAL_XLSX)
    result = adapter.fetch("2026-09")
    assert len(result.rejected_rows) == 3


def test_group_by_meter_sorts_by_read_ts() -> None:
    grouped = group_by_meter(read_meter_readings(REAL_XLSX).readings)
    assert "E-L-101" in grouped
    stamps = [r.read_ts for r in grouped["E-L-101"]]
    assert stamps == sorted(stamps)


def test_real_sample_shape_regression() -> None:
    """真实样例的整体形态（与竖切回归一致）：18 读数 + 3 被拒行。"""
    result = read_meter_readings(REAL_XLSX)
    assert result.encoding.startswith("xlsx")
    assert len(result.readings) == 18
    assert len(result.rejected_rows) == 3
