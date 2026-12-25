"""Task 20（id 20）验收：院内台账文件投递导入器。

覆盖五条路径：正常导入（xlsx + csv 两版）、缺列报错、日期格式混用、
楼栋名空格归一、重复行 upsert 且审计留痕（before/after）；另覆盖编码错、
往次结论导入与三个查询接口（ordered_changes / buckets / latest_conclusion）。

夹具用 openpyxl / 原生 csv 现场构造到 tmp_path，不依赖外部文件。
"""

from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import Workbook

from energy_detect import ledger as led
from energy_detect.ingest.file_adapter import EncodingError
from energy_detect.models import CN_TZ
from energy_detect.reference import (
    LedgerImportError,
    MissingColumnError,
    buckets,
    import_ledger_file,
    latest_conclusion,
    ordered_changes,
)

# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------

CHANGE_HEADER = [
    "meter_id", "old_meter_no", "new_meter_no", "change_date",
    "multiplier_before", "multiplier_after", "reason",
]
SCHEDULE_HEADER = ["building_code", "day_type", "window_start", "window_end", "label"]
CONCLUSION_HEADER = [
    "meter_id", "anomaly_type", "window_start", "conclusion",
    "checked_by", "checked_at", "work_order_no",
]


def _make_xlsx(path: Path, sheets: dict[str, list[list]]) -> Path:
    wb = Workbook()
    wb.remove(wb.active)
    for title, rows in sheets.items():
        ws = wb.create_sheet(title=title)
        for row in rows:
            ws.append(row)
    wb.save(path)
    return path


def _make_csv(path: Path, header: list[str], rows: list[list], encoding: str = "utf-8-sig") -> Path:
    text = ",".join(header) + "\n" + "".join(
        ",".join(str(v) for v in row) + "\n" for row in rows
    )
    path.write_bytes(text.encode(encoding))
    return path


@pytest.fixture()
def xlsx_ledger_file(tmp_path: Path) -> Path:
    """标准台账 xlsx：换表 2 行（日期格式混用）+ 作息 2 行（含空格楼栋名）+ 结论 1 行。"""
    return _make_xlsx(
        tmp_path / "台账-2026-10.xlsx",
        {
            "换表记录": [
                CHANGE_HEADER,
                ["E-M-201", "OLD-1", "NEW-1", "2026-09-15", 1.0, 10.0, "到期轮换"],
                ["E-M-201", "NEW-1", "NEW-2", "2026/10/1", 10.0, 10.0, "故障换表"],
            ],
            "楼栋作息": [
                SCHEDULE_HEADER,
                ["门诊𬭸楼", "workday", "19:00", "07:00", "夜间"],
                ["  门诊𬭸楼  ", "weekend", "9:00", "17:00", "周末白天"],
            ],
            "往次结论": [
                CONCLUSION_HEADER,
                ["E-M-201", "deviation_high", "2026-08-01", "上次确认为空调面板失灵",
                 "巡检-李某", "2026-08-05", "WO-0001"],
            ],
            "无关说明": [["本 sheet 与台账无关，应被跳过"]],
        },
    )


@pytest.fixture()
def fresh_ledger(tmp_path: Path):
    with led.Ledger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.migrate()
        yield ledger


# --------------------------------------------------------------------------
# 路径一：正常导入（xlsx 版）
# --------------------------------------------------------------------------


class TestImportXlsx:
    def test_import_all_three_tables(self, fresh_ledger, xlsx_ledger_file):
        report = import_ledger_file(xlsx_ledger_file, fresh_ledger)
        assert report.source_file == "台账-2026-10.xlsx"
        assert report.meter_changes.inserted == 2
        assert report.meter_changes.updated == 0
        assert report.schedules.inserted == 2
        assert report.conclusions.inserted == 1
        assert report.rejected_rows == ()
        assert "无关说明" in report.skipped_sheets

        changes = ordered_changes(fresh_ledger, "E-M-201")
        assert len(changes) == 2
        assert changes[0].multiplier_after == 10.0
        assert changes[1].source_row == 3  # 可点回源行号（表头占第 1 行）
        assert changes[1].source_file == "台账-2026-10.xlsx"

        buckets_map = buckets(fresh_ledger, "门诊𬭸楼")
        assert len(buckets_map["workday"]) == 1
        assert len(buckets_map["weekend"]) == 1

        got = latest_conclusion(fresh_ledger, "E-M-201", anomaly_type="deviation_high")
        assert got is not None
        assert got.work_order_no == "WO-0001"

    def test_import_first_time_writes_insert_audit(self, fresh_ledger, xlsx_ledger_file):
        import_ledger_file(xlsx_ledger_file, fresh_ledger)
        inserts = fresh_ledger.query_audit(action="ledger_insert")
        assert len(inserts) == 5  # 2 换表 + 2 作息 + 1 结论
        detail = inserts[0].detail
        assert detail["before"] is None
        assert detail["after"]["meter_id"] == "E-M-201"
        assert detail["file"] == "台账-2026-10.xlsx"
        assert detail["row"] >= 2
        assert detail["table"] in ("meter_change", "building_schedule", "past_conclusion")


# --------------------------------------------------------------------------
# 路径一（续）：正常导入（csv 版，gb18030 + 中文表头别名）
# --------------------------------------------------------------------------


class TestImportCsv:
    def test_import_csv_gb18030_chinese_headers(self, tmp_path: Path, fresh_ledger):
        path = _make_csv(
            tmp_path / "换表记录.csv",
            ["表计编号", "换表日期", "换表前倍率", "换表后倍率", "旧表号", "新表号", "原因"],
            [
                ["E-M-301", "2026-07-01", 1, 40, "OLD-9", "NEW-9", "新装投运"],
                ["W-401", "2026/8/1", 1, 1, "", "", "水表周期轮换"],
            ],
            encoding="gb18030",
        )
        report = import_ledger_file(path, fresh_ledger)
        assert report.meter_changes.inserted == 2
        assert report.rejected_rows == ()

        changes = ordered_changes(fresh_ledger, "E-M-301")
        assert len(changes) == 1
        assert changes[0].multiplier_before == 1.0
        assert changes[0].multiplier_after == 40.0
        assert changes[0].change_date == datetime(2026, 7, 1, tzinfo=CN_TZ)
        # 混用日期 2026/8/1 与 2026-08-01 归一到同一业务键（同日只一行）
        assert ordered_changes(fresh_ledger, "W-401")[0].change_date == datetime(2026, 8, 1, tzinfo=CN_TZ)

    def test_import_csv_schedule_classification(self, tmp_path: Path, fresh_ledger):
        path = _make_csv(
            tmp_path / "楼栋作息.csv",
            ["楼栋编码", "日类型", "窗口开始", "窗口结束", "标签"],
            [["住院部𬭸楼", "节假日", "00:00", "23:59", "全天"]],
        )
        report = import_ledger_file(path, fresh_ledger)
        assert report.schedules.inserted == 1
        rows = buckets(fresh_ledger, "住院部𬭸楼")
        assert rows["holiday"][0].window_end == "23:59"

    def test_unrecognized_encoding_raises(self, tmp_path: Path, fresh_ledger):
        path = tmp_path / "坏编码.csv"
        path.write_bytes(b"\xff\xff\xff,\xfe\xfd\xfc\n")
        with pytest.raises(EncodingError):
            import_ledger_file(path, fresh_ledger)


# --------------------------------------------------------------------------
# 路径二：缺列显式报错（点名缺哪些列，且不写半截台账）
# --------------------------------------------------------------------------


class TestMissingColumn:
    def test_missing_required_columns_named(self, tmp_path: Path, fresh_ledger):
        path = _make_xlsx(
            tmp_path / "缺列.xlsx",
            {"换表记录": [["meter_id", "change_date"], ["E-M-201", "2026-09-15"]]},
        )
        with pytest.raises(MissingColumnError) as exc_info:
            import_ledger_file(path, fresh_ledger)
        message = str(exc_info.value)
        assert "multiplier_before" in message
        assert "multiplier_after" in message
        assert "换表记录" in message
        # 解析失败发生在任何写入之前：台账保持为空
        conn = fresh_ledger.connect()
        assert conn.execute("SELECT COUNT(*) AS n FROM meter_change").fetchone()["n"] == 0
        assert fresh_ledger.query_audit(action="ledger_insert") == []

    def test_unknown_sheet_only_raises(self, tmp_path: Path, fresh_ledger):
        path = _make_xlsx(tmp_path / "无台账.xlsx", {"读数明细": [["meter_id"], ["E-M-1"]]})
        with pytest.raises(LedgerImportError) as exc_info:
            import_ledger_file(path, fresh_ledger)
        assert "换表记录" in str(exc_info.value)


# --------------------------------------------------------------------------
# 路径三：日期格式混用（2026-10-01 与 2026/10/1 并存 → 统一解析）
# --------------------------------------------------------------------------


class TestMixedDateFormats:
    def test_mixed_formats_unified_to_datetime(self, tmp_path: Path, fresh_ledger):
        path = _make_xlsx(
            tmp_path / "混用日期.xlsx",
            {
                "换表记录": [
                    CHANGE_HEADER,
                    ["E-M-501", "A", "B", "2026-09-15", 1, 1, "混用一"],
                    ["E-M-501", "B", "C", "2026/10/1", 1, 1, "混用二"],
                    ["E-M-501", "C", "D", datetime(2026, 11, 5), 1, 1, "Excel 日期单元格"],
                    ["E-M-501", "D", "E", " 2026-12-01 ", 1, 1, "带空格"],
                ],
            },
        )
        report = import_ledger_file(path, fresh_ledger)
        assert report.meter_changes.inserted == 4
        assert report.rejected_rows == ()

        changes = ordered_changes(fresh_ledger, "E-M-501")
        assert [c.change_date for c in changes] == [
            datetime(2026, 9, 15, tzinfo=CN_TZ),
            datetime(2026, 10, 1, tzinfo=CN_TZ),
            datetime(2026, 11, 5, tzinfo=CN_TZ),
            datetime(2026, 12, 1, tzinfo=CN_TZ),
        ]

    def test_unparseable_date_goes_to_rejected_rows(self, tmp_path: Path, fresh_ledger):
        path = _make_xlsx(
            tmp_path / "坏日期.xlsx",
            {
                "换表记录": [
                    CHANGE_HEADER,
                    ["E-M-501", "A", "B", "不是日期", 1, 1, "脏行"],
                    ["E-M-502", "A", "B", "2026-09-15", 1, 1, "正常行"],
                ],
            },
        )
        report = import_ledger_file(path, fresh_ledger)
        assert report.meter_changes.inserted == 1
        assert len(report.rejected_rows) == 1
        assert report.rejected_rows[0].source_row == 2
        assert "换表日期" in report.rejected_rows[0].reason


# --------------------------------------------------------------------------
# 路径四：楼栋名带前后空格 → strip 归一
# --------------------------------------------------------------------------


class TestBuildingNameNormalization:
    def test_padded_building_code_normalized(self, tmp_path: Path, fresh_ledger):
        path = _make_xlsx(
            tmp_path / "空格楼栋.xlsx",
            {
                "楼栋作息": [
                    SCHEDULE_HEADER,
                    ["  门诊𬭸楼 ", "workday", "19:00", "07:00", "夜间"],
                    ["门诊𬭸楼", "weekend", "09:00", "17:00", "周末"],
                ],
            },
        )
        import_ledger_file(path, fresh_ledger)
        # 带空格与不带空格归一到同一楼栋：两行进同一分桶结果
        rows = buckets(fresh_ledger, "门诊𬭸楼")
        assert len(rows["workday"]) == 1
        assert len(rows["weekend"]) == 1
        assert rows["workday"][0].building_code == "门诊𬭸楼"
        # 时段窗归一为补零 HH:MM（9:00 → 09:00）
        assert rows["weekend"][0].window_start == "09:00"


# --------------------------------------------------------------------------
# 路径五：重复行按业务键 upsert，且审计留痕（before / after / file / row）
# --------------------------------------------------------------------------


class TestUpsertAudit:
    def test_reimport_same_file_updates_with_audit(self, fresh_ledger, xlsx_ledger_file):
        import_ledger_file(xlsx_ledger_file, fresh_ledger)
        assert fresh_ledger.query_audit(action="ledger_upsert") == []

        report2 = import_ledger_file(xlsx_ledger_file, fresh_ledger)
        assert report2.meter_changes.inserted == 0
        assert report2.meter_changes.updated == 2
        assert report2.schedules.updated == 2
        assert report2.conclusions.updated == 1
        # 不产生第二条：换表仍 2 行
        assert len(ordered_changes(fresh_ledger, "E-M-201")) == 2

        upserts = fresh_ledger.query_audit(action="ledger_upsert")
        assert len(upserts) == 5
        for rec in upserts:
            d = rec.detail
            assert d["before"] is not None  # 旧值
            assert d["after"] is not None  # 新值
            assert d["file"] == "台账-2026-10.xlsx"
            assert d["row"] >= 2

    def test_intra_file_duplicate_key_second_row_updates_first(self, tmp_path: Path, fresh_ledger):
        path = _make_xlsx(
            tmp_path / "文件内重复.xlsx",
            {
                "换表记录": [
                    CHANGE_HEADER,
                    ["E-M-601", "OLD-A", "NEW-A", "2026-09-15", 1.0, 10.0, "初投"],
                    ["E-M-601", "OLD-A", "NEW-A", "2026-09-15", 1.0, 40.0, "倍率修正"],
                ],
            },
        )
        report = import_ledger_file(path, fresh_ledger)
        assert report.meter_changes.inserted == 1
        assert report.meter_changes.updated == 1
        # 业务键 meter_id+change_date：同键只留一行，取后投的倍率
        changes = ordered_changes(fresh_ledger, "E-M-601")
        assert len(changes) == 1
        assert changes[0].multiplier_after == 40.0

        actions = [rec.action for rec in fresh_ledger.query_audit()]
        assert actions == ["ledger_insert", "ledger_upsert"]
        upsert_rec = fresh_ledger.query_audit(action="ledger_upsert")[0]
        assert upsert_rec.detail["before"]["multiplier_after"] == 10.0
        assert upsert_rec.detail["after"]["multiplier_after"] == 40.0
        assert upsert_rec.detail["table"] == "meter_change"
        assert upsert_rec.meter_id == "E-M-601"

    def test_schedule_duplicate_key_same_window(self, tmp_path: Path, fresh_ledger):
        path = _make_xlsx(
            tmp_path / "作息重复.xlsx",
            {
                "楼栋作息": [
                    SCHEDULE_HEADER,
                    ["内科楼", "workday", "9:00", "17:00", "旧标签"],
                    ["内科楼", "workday", "09:00", "18:00", "新标签"],
                ],
            },
        )
        report = import_ledger_file(path, fresh_ledger)
        # 9:00 与 09:00 归一到同一业务键 → 第二行是 upsert 而非插入
        assert report.schedules.inserted == 1
        assert report.schedules.updated == 1
        rows = fresh_ledger.query_schedules(building_code="内科楼")
        assert len(rows) == 1
        assert rows[0].window_end == "18:00"
        assert rows[0].label == "新标签"


# --------------------------------------------------------------------------
# 查询接口业务语义
# --------------------------------------------------------------------------


class TestQueryInterfaces:
    def test_buckets_always_has_three_day_types(self, fresh_ledger):
        rows = buckets(fresh_ledger, "不存在的楼")
        assert set(rows) == {"workday", "weekend", "holiday"}
        assert rows == {"workday": [], "weekend": [], "holiday": []}

    def test_latest_conclusion_without_type(self, fresh_ledger, xlsx_ledger_file):
        import_ledger_file(xlsx_ledger_file, fresh_ledger)
        assert latest_conclusion(fresh_ledger, "E-M-201") is not None
        assert latest_conclusion(fresh_ledger, "E-M-201", anomaly_type="step_up") is None
        assert latest_conclusion(fresh_ledger, "没有这块表") is None
