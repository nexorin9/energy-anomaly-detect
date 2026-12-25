#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成真实形态的抄表样例（xlsx + GB18030 csv）。

样例刻意保留院内抄表表的真实毛病，用于验证读取层：

* 表头跨两行（第一行分组标题，第二行字段名）
* 楼栋分组用纵向合并单元格
* 楼栋名含生僻字（``䶮`` 仅 GB18030 可编码，``𬭸`` 为四字节 GB18030）
* 单位列混用 kWh / m3
* 部分行 ``倍率`` 列缺失
* 空值行、文本脏行、汇总行并存
* 抄表日期跨多个期间，供「本期 vs 往期均值」比对

用法::

    python scripts/make_sample_workbook.py

产出（幂等，可重复运行）::

    tests/samples/meter-reading-2026-10.xlsx
    tests/samples/meter-reading-2026-10.csv   # GB18030 编码，与 xlsx 同源数据
"""

from __future__ import annotations

import csv
import io
from datetime import date
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "tests" / "samples"
XLSX_PATH = SAMPLE_DIR / "meter-reading-2026-10.xlsx"
CSV_PATH = SAMPLE_DIR / "meter-reading-2026-10.csv"

# 楼栋名含生僻字：``䶮`` 在 GBK 下不可编码，``𬭸`` 需四字节 GB18030
B_LIVING = "住院部䶮楼"
B_OUTPATIENT = "门诊𬭸楼"
B_POWER = "动力中心"
B_BOILER = "锅炉房"

# 列定义：字段名 -> (分组标题 or None, 字段名, 列宽)
COLUMNS = [
    (None, "楼栋", 16),
    (None, "科室", 14),
    (None, "表计编号", 14),
    (None, "表计型号", 12),
    ("抄表读数", "表底读数", 12),
    ("抄表读数", "本期用量", 12),
    ("抄表读数", "单位", 8),
    (None, "倍率", 8),
    (None, "抄表状态", 10),
    (None, "抄表人", 10),
    (None, "抄表日期", 12),
]

# (楼栋, 科室, 表计编号, 表计型号, 表底读数, 本期用量, 单位, 倍率, 状态, 抄表人, 抄表日期)
ROWS: list[tuple] = [
    # —— 住院部䶮楼 ——
    (B_LIVING, "住院部一区", "E-L-101", "DT862", 39200.0, 12000.0, "kWh", None, "正常", "张伟", date(2026, 8, 31)),
    (B_LIVING, "住院部一区", "E-L-102", "DT862", 16800.0, 6300.0, "kWh", 1, "正常", "张伟", date(2026, 8, 31)),
    (B_LIVING, "住院部一区", "E-L-101", "DT862", 51100.0, 11900.0, "kWh", None, "正常", "张伟", date(2026, 9, 30)),
    (B_LIVING, "住院部一区", "E-L-102", "DT862", 23100.0, 6300.0, "kWh", 1, "正常", "张伟", date(2026, 9, 30)),
    (B_LIVING, "住院部一区", "E-L-101", "DT862", 63200.0, 12100.0, "kWh", None, "正常", "张伟", date(2026, 10, 31)),
    (B_LIVING, "住院部一区", "E-L-102", "DT862", 29450.0, 6350.0, "kWh", 1, "正常", "李静", date(2026, 10, 31)),
    (B_LIVING, "住院部二区", "W-201", "IC卡", 8200.0, 1450.0, "m3", 1, "正常", "李静", date(2026, 10, 31)),
    (B_LIVING, "住院部二区", "E-L-103", "DT862", 4100.0, 0.0, "kWh", 1, "故障", "李静", date(2026, 10, 31)),
    # —— 门诊𬭸楼 ——
    (B_OUTPATIENT, "门诊大厅", "E-M-201", "DT862", 10600.0, 5000.0, "kWh", 1, "正常", "王芳", date(2026, 8, 31)),
    (B_OUTPATIENT, "门诊大厅", "E-M-203", "DT862", 8900.0, 3100.0, "kWh", 1, "正常", "王芳", date(2026, 8, 31)),
    (B_OUTPATIENT, "门诊大厅", "E-M-201", "DT862", 15800.0, 5200.0, "kWh", 1, "正常", "王芳", date(2026, 9, 30)),
    (B_OUTPATIENT, "门诊大厅", "E-M-203", "DT862", 12000.0, 3000.0, "kWh", 1, "正常", "王芳", date(2026, 9, 30)),
    (B_OUTPATIENT, "门诊大厅", "E-M-201", "DT862", 23300.0, 7500.0, "kWh", 1, "正常", "王芳", date(2026, 10, 31)),
    (B_OUTPATIENT, "门诊大厅", "E-M-203", "DT862", 13500.0, 1500.0, "kWh", 1, "正常", "赵强", date(2026, 10, 31)),
    # —— 动力中心 ——
    (B_POWER, "动力科", "E-P-301", "DT135", 123456.78, 34500.0, "kWh", 1, "正常", "赵强", date(2026, 10, 31)),
    (B_POWER, "动力科", "W-P-302", "IC卡", 5600.0, 980.0, "m3", 1, "正常", "赵强", date(2026, 10, 31)),
    (B_POWER, "动力科", "E-P-303", "DT135", 22000.0, 6100.0, "kWh", 1, "正常", "赵强", date(2026, 9, 30)),
    (B_POWER, "动力科", "E-P-303", "DT135", 28100.0, 6100.0, "kWh", 1, "正常", "赵强", date(2026, 10, 31)),
    # —— 锅炉房：脏数据三行（文本值 / 空值 / 汇总行）——
    (B_BOILER, "动力科", "E-B-401", "DT862", "待核", 850.0, "kWh", 1, "异常", "赵强", date(2026, 10, 31)),
    (B_BOILER, "动力科", "E-B-402", "DT862", None, None, "kWh", 1, "正常", "赵强", date(2026, 10, 31)),
    (B_BOILER, "动力科", "合计", "—", 99999.0, 88888.0, "kWh", 1, "正常", "赵强", date(2026, 10, 31)),
]

SUMMARY_ROW_IDS = {"合计", "小计", "总计"}


def _build_xlsx(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "2026年分项抄表"

    ncols = len(COLUMNS)

    # 第一行：分组标题（横跨「抄表读数」三列，其余字段纵向合并两行）
    ws.cell(row=1, column=1, value="2026 年 8—10 月动力科分项用能抄表记录")
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=ncols)
    ws.cell(row=1, column=1).font = Font(bold=True, size=12)
    ws.cell(row=1, column=1).alignment = Alignment(horizontal="center")

    # 第二行：分组标题行；第三行：字段名行（表头跨两行）
    header_top = 2
    header_leaf = 3

    # 无分组标题的字段：纵向合并两行，标题写在第一行
    for i, (group, leaf, _w) in enumerate(COLUMNS, start=1):
        if group is None:
            ws.merge_cells(start_row=header_top, start_column=i, end_row=header_leaf, end_column=i)
            ws.cell(row=header_top, column=i, value=leaf)

    # 有分组标题的字段：横向合并分组区间，标题写在第一行
    grp_start = None
    grp_name = None
    for i, (group, _leaf, _w) in enumerate(COLUMNS, start=1):
        if group is not None and grp_start is None:
            grp_start, grp_name = i, group
        if group is None and grp_start is not None:
            ws.merge_cells(start_row=header_top, start_column=grp_start, end_row=header_top, end_column=i - 1)
            ws.cell(row=header_top, column=grp_start, value=grp_name)
            grp_start, grp_name = None, None
    if grp_start is not None:
        ws.merge_cells(start_row=header_top, start_column=grp_start, end_row=header_top, end_column=ncols)
        ws.cell(row=header_top, column=grp_start, value=grp_name)

    # 分组列的字段名落在第三行；非分组列已纵向合并，字段名在第二行
    for i, (group, leaf, _w) in enumerate(COLUMNS, start=1):
        if group is not None:
            ws.cell(row=header_leaf, column=i, value=leaf)
    for i, (_group, _leaf, width) in enumerate(COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = width

    # 数据行（楼栋分组纵向合并）
    data_start = header_leaf + 1
    building_col = 1
    row_idx = data_start
    prev_building = None
    block_start = data_start
    for row in ROWS:
        if prev_building is not None and row[0] != prev_building:
            ws.merge_cells(start_row=block_start, start_column=building_col, end_row=row_idx - 1, end_column=building_col)
            block_start = row_idx
        for i, value in enumerate(row, start=1):
            if i == building_col and value == prev_building:
                continue  # 合并单元格区域不重复写值
            ws.cell(row=row_idx, column=i, value=value)
        prev_building = row[0]
        row_idx += 1
    ws.merge_cells(start_row=block_start, start_column=building_col, end_row=row_idx - 1, end_column=building_col)

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


def _build_csv(path: Path) -> None:
    """同源数据导出为 GB18030 编码 csv（院内抄表系统常见的导出格式）。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([leaf for _g, leaf, _w in COLUMNS])
    for row in ROWS:
        writer.writerow(["" if v is None else (v.isoformat() if isinstance(v, date) else v) for v in row])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue().encode("gb18030"))


def main() -> int:
    _build_xlsx(XLSX_PATH)
    _build_csv(CSV_PATH)
    print(f"已生成 {XLSX_PATH.relative_to(SAMPLE_DIR.parent.parent)}")
    print(f"已生成 {CSV_PATH.relative_to(SAMPLE_DIR.parent.parent)}（GB18030）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
