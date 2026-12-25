#!/usr/bin/env python3
"""生成三形态 conformance 夹具（Task 19）。

同一份脱敏的 6 条干净读数样例，落地成三种取数形态，且 ``source_row`` 对齐（物理行
4–9），使 conformance 能断言**含 source_row 在内逐字段相等**：

* (a) xlsx 文件   ``tests/samples/conformance/meter-reading-conformance.xlsx``
  —— 标题行 + 跨两行表头 + 楼栋纵向合并单元格，数据落在物理行 4–9；
* (b) sqlite 视图 ``tests/samples/conformance/energy-view-conformance.sqlite3``
  —— 视图 ``v_energy_meter_reading`` 行带显式 ``source_row`` 元数据列（平台记录
  携带源系统行号，语义合理），``cum_value``/``period_value`` 以 VARCHAR 入库；
* (c) HTTP JSON   ``tests/samples/conformance/http-pages-conformance.json``
  —— 两页各 3 条，每条记录带 ``source_row`` 字段（同语义）。

可重跑（覆盖旧夹具）：``python scripts/make_conformance_sample.py``。
"""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
from pathlib import Path

from openpyxl import Workbook

OUT_DIR = Path(__file__).resolve().parents[1] / "tests" / "samples" / "conformance"

XLSX_PATH = OUT_DIR / "meter-reading-conformance.xlsx"
SQLITE_PATH = OUT_DIR / "energy-view-conformance.sqlite3"
HTTP_PATH = OUT_DIR / "http-pages-conformance.json"

PERIOD = "2026-10"
READ_TS = "2026-10-31"

#: 6 条干净读数：(source_row, meter_id, building, dept, unit, cum, period_val, multiplier, model, status_cn, status_en)
#: 末行倍率缺失（None）→ 三形态都应标 metric_unset 且 multiplier=1.0
READINGS: list[tuple] = [
    (4, "E-CF-101", "住院部楼", "住院部一区", "kWh", 10100, 320, 1, "DT862", "正常", "normal"),
    (5, "W-CF-201", "住院部楼", "住院部二区", "m3", 8200.5, 145, 1, "IC卡", "正常", "normal"),
    (6, "E-CF-102", "门诊楼", "门诊大厅", "kWh", 23300, 750, 2, "DT862", "正常", "normal"),
    (7, "S-CF-301", "门诊楼", "动力科", "t", 4560.25, 88.5, 1, "DT135", "故障", "fault"),
    (8, "E-CF-103", "动力中心", "动力科", "kWh", 9900, 0, 1, "DT862", "停用", "stopped"),
    (9, "W-CF-202", "动力中心", "动力科", "m3", 1200, 36, None, "IC卡", "正常", "normal"),
]

#: 楼栋纵向合并的分组起始行（A4:A5 / A6:A7 / A8:A9）
GROUP_START_ROWS = {4, 6, 8}

HEADER_LINE1 = ["楼栋", "科室", "表计编号", "表计型号", "抄表读数", None, None, "倍率", "抄表状态", "抄表人", "抄表日期"]
HEADER_LINE2 = [None, None, None, None, "表底读数", "本期用量", "单位", None, None, None, None]
HEADER_MERGES = ["A1:K1", "A2:A3", "B2:B3", "C2:C3", "D2:D3", "E2:G2", "H2:H3", "I2:I3", "J2:J3", "K2:K3"]


def build_xlsx(path: Path) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "抄表记录"
    ws.append(["分项用能抄表记录（conformance 脱敏样例）"])
    ws.append(HEADER_LINE1)
    ws.append(HEADER_LINE2)
    read_date = _dt.datetime(2026, 10, 31)
    for (srow, mid, bld, dept, unit, cum, pv, mult, model, st_cn, _st_en) in READINGS:
        bld_cell = bld if srow in GROUP_START_ROWS else None
        ws.append([bld_cell, dept, mid, model, cum, pv, unit, mult, st_cn, "张伟", read_date])
    for rng in ["A4:A5", "A6:A7", "A8:A9"] + HEADER_MERGES:
        ws.merge_cells(rng)
    wb.save(path)
    wb.close()


def build_sqlite(path: Path) -> None:
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE meter_reading_base ("
        "source_row INTEGER, meter_id TEXT, building_code TEXT, dept_code TEXT, "
        "energy_type TEXT, unit TEXT, read_ts TEXT, period TEXT, cum_value TEXT, "
        "period_value TEXT, multiplier TEXT, meter_model TEXT, status TEXT)"
    )
    conn.execute("CREATE VIEW v_energy_meter_reading AS SELECT * FROM meter_reading_base")
    for (srow, mid, bld, dept, unit, cum, pv, mult, model, _st_cn, st_en) in READINGS:
        conn.execute(
            "INSERT INTO meter_reading_base VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                srow, mid, bld, dept, None, unit, READ_TS, PERIOD,
                str(cum), str(pv), (str(mult) if mult is not None else None), model, st_en,
            ),
        )
    conn.commit()
    conn.close()


def build_http(path: Path) -> None:
    pages: list[dict] = []
    for i in range(0, len(READINGS), 3):
        chunk = READINGS[i : i + 3]
        items = []
        for (srow, mid, bld, dept, unit, cum, pv, mult, model, _st_cn, st_en) in chunk:
            items.append(
                {
                    "meter_id": mid,
                    "building_code": bld,
                    "dept_code": dept,
                    "unit": unit,
                    "read_ts": READ_TS,
                    "cum_value": cum,
                    "period_value": pv,
                    "multiplier": mult,
                    "meter_model": model,
                    "status": st_en,
                    "source_row": srow,
                }
            )
        next_cursor = str(i // 3 + 1) if i + 3 < len(READINGS) else None
        pages.append({"items": items, "next_cursor": next_cursor})
    path.write_text(json.dumps(pages, ensure_ascii=False, indent=2), encoding="utf-8")


def build_all(out_dir: Path | None = None) -> dict[str, Path]:
    target = out_dir or OUT_DIR
    target.mkdir(parents=True, exist_ok=True)
    build_xlsx(target / XLSX_PATH.name)
    build_sqlite(target / SQLITE_PATH.name)
    build_http(target / HTTP_PATH.name)
    return {
        "xlsx": target / XLSX_PATH.name,
        "sqlite": target / SQLITE_PATH.name,
        "http": target / HTTP_PATH.name,
    }


if __name__ == "__main__":
    paths = build_all()
    print("conformance 夹具已生成：")
    for kind, p in paths.items():
        print(f"  [{kind}] {p}  ({p.stat().st_size} bytes)")
    print(f"  样例读数 {len(READINGS)} 条，期间 {PERIOD}，source_row 4–9 三形态对齐")
