"""只读 SQL 视图 adapter 测试（Task 17）。

用 sqlite3 替身库覆盖六条路径：正常读取、连不上、无 SELECT 权限、视图改名、
VARCHAR 强转、非 UTF-8 编码回退；并断言适配层源码只含 SELECT、无任何写侧语句，
连不上时报错只显 DSN 主机名、绝不回显口令。
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

from energy_detect.ingest.base import (
    CHANNEL_SQL,
    DatabaseConnectError,
    IngestError,
    PermissionDenied,
    ViewNotFound,
)
from energy_detect.ingest.sql_adapter import SqlViewAdapter, dsn_host

COLUMNS = (
    "source_row, meter_id, building_code, dept_code, energy_type, unit, "
    "read_ts, period, cum_value, period_value, multiplier, meter_model, status"
)


def make_db(path: Path, rows: list[tuple], *, table: str = "meter_reading_base", view: str = "v_energy_meter_reading") -> None:
    """构造替身库：基表 + 视图（视图名即适配层查询的对象名）。"""
    conn = sqlite3.connect(path)
    conn.execute(
        f"CREATE TABLE {table} (source_row INTEGER, meter_id TEXT, building_code TEXT, "
        f"dept_code TEXT, energy_type TEXT, unit TEXT, read_ts TEXT, period TEXT, "
        f"cum_value TEXT, period_value TEXT, multiplier TEXT, meter_model TEXT, status TEXT)"
    )
    conn.execute(f"CREATE VIEW {view} AS SELECT * FROM {table}")
    conn.executemany(f"INSERT INTO {table} ({COLUMNS}) VALUES ({', '.join('?' * 13)})", rows)
    conn.commit()
    conn.close()


def sqlite_factory(db_path: Path):
    def factory(dsn: str, user: str, password: str) -> sqlite3.Connection:
        return sqlite3.connect(db_path)

    return factory


CLEAN_ROWS = [
    (4, "E-CF-101", "住院部楼", "住院部一区", "electric", "kWh", "2026-10-31", "2026-10", "10100", "320", "1", "DT862", "正常"),
    (5, "W-CF-201", "住院部楼", "住院部二区", "water", "m3", "2026-10-31", "2026-10", "8200.5", "145", "1", "IC卡", "正常"),
    (6, "S-CF-301", "门诊楼", "动力科", "steam", "t", "2026-10-31", "2026-10", "4560.25", "88.5", "2", "DT135", "故障"),
]


# ---------------------------------------------------------------------------
# 1. 正常读取
# ---------------------------------------------------------------------------


def test_normal_read(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    make_db(db, CLEAN_ROWS)
    adapter = SqlViewAdapter(connection_factory=sqlite_factory(db))

    result = adapter.fetch("2026-10")
    assert result.channel == CHANNEL_SQL
    assert len(result.readings) == 3
    assert result.rejected_rows == []
    assert result.encoding_fallback is False

    by_id = {r.meter_id: r for r in result.readings}
    assert by_id["E-CF-101"].energy_type == "electric"
    assert by_id["E-CF-101"].unit == "kWh"
    assert by_id["E-CF-101"].cum_value == 10100.0
    assert by_id["E-CF-101"].period_value == 320.0
    assert by_id["S-CF-301"].status == "fault"
    assert by_id["S-CF-301"].multiplier == 2.0
    # source_row 来自视图的显式元数据列
    assert [r.source_row for r in sorted(result.readings, key=lambda r: r.source_row)] == [4, 5, 6]


def test_building_code_filter(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    make_db(db, CLEAN_ROWS)
    adapter = SqlViewAdapter(connection_factory=sqlite_factory(db))
    result = adapter.fetch("2026-10", building_code="住院部楼")
    assert len(result.readings) == 2
    assert all(r.building_code == "住院部楼" for r in result.readings)


def test_only_select_is_issued(tmp_path: Path) -> None:
    """适配层对连接只发 SELECT，源码与运行路径都不得出现写侧语句。"""
    db = tmp_path / "energy.sqlite3"
    make_db(db, CLEAN_ROWS)

    executed: list[str] = []

    class RecordingCursor:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, args=None):
            executed.append(sql)
            return self._inner.execute(sql, args or [])

        @property
        def description(self):
            return self._inner.description

        def fetchall(self):
            return self._inner.fetchall()

    class RecordingConnection:
        def __init__(self, inner):
            self._inner = inner

        def cursor(self):
            return RecordingCursor(self._inner.cursor())

        def close(self):
            self._inner.close()

    def factory(dsn, user, password):
        return RecordingConnection(sqlite3.connect(db))

    SqlViewAdapter(connection_factory=factory).fetch("2026-10")
    assert executed, "应当发出查询"
    for sql in executed:
        assert sql.strip().upper().startswith("SELECT"), f"只读连接不得发出非 SELECT：{sql}"


def test_adapter_source_has_no_write_statements() -> None:
    """源码级断言：sql_adapter.py 不出现 INSERT/UPDATE/DELETE/CREATE 等写侧字样。"""
    src = (Path(__file__).resolve().parents[1] / "src" / "energy_detect" / "ingest" / "sql_adapter.py").read_text(encoding="utf-8")
    forbidden = re.compile(r"\b(insert|update|delete|create|drop|alter|truncate|grant|revoke)\b", re.IGNORECASE)
    matches = forbidden.findall(src)
    assert not matches, f"只读适配层源码不得含写侧语句关键字：{matches}"


# ---------------------------------------------------------------------------
# 2. 连不上：显式报错、只显主机名、不回显口令
# ---------------------------------------------------------------------------


def test_connect_failure_hides_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENERGY_DB_DSN", "dbhost.internal:1521/ENERGY")
    monkeypatch.setenv("ENERGY_DB_USER", "reader")
    monkeypatch.setenv("ENERGY_DB_PASSWORD", "s3cr3t-pass")

    def raising_factory(dsn, user, password):
        # 模拟驱动把口令回显进异常文本——适配层必须吞掉它
        raise sqlite3.OperationalError(f"login failed for {user} with password {password} to {dsn}")

    adapter = SqlViewAdapter(connection_factory=raising_factory)
    with pytest.raises(DatabaseConnectError) as excinfo:
        adapter.fetch("2026-10")

    text = str(excinfo.value)
    assert excinfo.value.error_code == "INGEST_DB_CONNECT"
    assert "dbhost.internal" in text, "报错应指出 DSN 主机名"
    assert "s3cr3t-pass" not in text, "报错绝不回显口令"
    assert isinstance(excinfo.value, IngestError)


def test_dsn_host_extraction() -> None:
    assert dsn_host("dbhost.internal:1521/ENERGY") == "dbhost.internal"
    assert dsn_host("SERVER=ora-host,1521;DATABASE=ENERGY") == "ora-host"
    assert dsn_host("") == "(空 DSN)"


def test_missing_credentials_raises_naming_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("ENERGY_DB_DSN", "ENERGY_DB_USER", "ENERGY_DB_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    adapter = SqlViewAdapter()  # 无注入工厂 → 走生产路径，需环境变量凭据
    with pytest.raises(IngestError) as excinfo:
        adapter.fetch("2026-10")
    text = str(excinfo.value)
    assert "ENERGY_DB_DSN" in text
    assert "凭据" in text


# ---------------------------------------------------------------------------
# 3. 无 SELECT 权限 → PermissionDenied
# ---------------------------------------------------------------------------


def test_no_select_permission() -> None:
    class DeniedCursor:
        def execute(self, sql, args=None):
            raise sqlite3.OperationalError("permission denied for view v_energy_meter_reading")

    class DeniedConnection:
        def cursor(self):
            return DeniedCursor()

        def close(self):
            pass

    adapter = SqlViewAdapter(connection_factory=lambda dsn, user, password: DeniedConnection())
    with pytest.raises(PermissionDenied) as excinfo:
        adapter.fetch("2026-10")
    assert excinfo.value.error_code == "INGEST_PERMISSION_DENIED"
    assert "只读账号缺 SELECT 权限，请信息科授予视图读权限" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. 视图改名（对象不存在）→ ViewNotFound，给出期望名与实际名
# ---------------------------------------------------------------------------


def test_view_renamed_raises_view_not_found(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    # 库里只有改名后的视图，适配层默认查 v_energy_meter_reading → 对象不存在
    make_db(db, CLEAN_ROWS, view="v_energy_meter_reading_v2")
    adapter = SqlViewAdapter(connection_factory=sqlite_factory(db))  # 默认视图名
    with pytest.raises(ViewNotFound) as excinfo:
        adapter.fetch("2026-10")
    assert excinfo.value.error_code == "INGEST_VIEW_NOT_FOUND"
    text = str(excinfo.value)
    assert "v_energy_meter_reading" in text, "应给出期望视图名"
    assert "实际名" in text, "应给出报错中的实际名供信息科对照"


def test_view_name_override_finds_renamed_view(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    make_db(db, CLEAN_ROWS, view="v_energy_meter_reading_v2")
    adapter = SqlViewAdapter(connection_factory=sqlite_factory(db), view_name="v_energy_meter_reading_v2")
    result = adapter.fetch("2026-10")
    assert len(result.readings) == 3


# ---------------------------------------------------------------------------
# 5. VARCHAR 强转：千分位 / 全角数字 / 非法值进 rejected_rows
# ---------------------------------------------------------------------------


def test_varchar_coercion_and_invalid_rejected(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    rows = [
        # 千分位逗号 + 全角数字
        (4, "E-1", "住院部楼", "一区", "electric", "kWh", "2026-10-31", "2026-10", "12,345.6", "１２３", "1", "DT862", "正常"),
        # 非法 cum_value → 被拒（带 source_row），不静默置 0
        (5, "E-2", "住院部楼", "一区", "electric", "kWh", "2026-10-31", "2026-10", "abc", "50", "1", "DT862", "正常"),
    ]
    make_db(db, rows)
    adapter = SqlViewAdapter(connection_factory=sqlite_factory(db))
    result = adapter.fetch("2026-10")

    assert len(result.readings) == 1
    assert result.readings[0].cum_value == 12345.6
    assert result.readings[0].period_value == 123.0

    assert len(result.rejected_rows) == 1
    rej = result.rejected_rows[0]
    assert rej.source_row == 5
    assert "无法解析" in rej.reason


def test_multiplier_missing_marks_metric_unset(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    rows = [
        (4, "E-1", "住院部楼", "一区", "electric", "kWh", "2026-10-31", "2026-10", "100", "20", None, "DT862", "正常"),
    ]
    make_db(db, rows)
    result = SqlViewAdapter(connection_factory=sqlite_factory(db)).fetch("2026-10")
    assert result.readings[0].multiplier == 1.0
    assert "metric_unset" in result.readings[0].flags


# ---------------------------------------------------------------------------
# 6. 非 UTF-8：原始字节解码，latin-1 回退并标 encoding_fallback
# ---------------------------------------------------------------------------


def test_non_utf8_bytes_trigger_encoding_fallback(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    gb_building = sqlite3.Binary("锅炉房".encode("gb18030"))  # 非 UTF-8 字节
    rows = [
        (4, "E-1", gb_building, "动力科", "electric", "kWh", "2026-10-31", "2026-10", "100", "20", "1", "DT862", "正常"),
    ]
    make_db(db, rows)
    result = SqlViewAdapter(connection_factory=sqlite_factory(db)).fetch("2026-10")
    assert result.encoding_fallback is True, "latin-1 回退必须在批次上打标"
    assert len(result.readings) == 1
    assert isinstance(result.readings[0].building_code, str)


def test_utf8_rows_do_not_set_fallback(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    make_db(db, CLEAN_ROWS)
    result = SqlViewAdapter(connection_factory=sqlite_factory(db)).fetch("2026-10")
    assert result.encoding_fallback is False


# ---------------------------------------------------------------------------
# 边界：period 必填、视图名白名单
# ---------------------------------------------------------------------------


def test_empty_period_raises(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    make_db(db, CLEAN_ROWS)
    adapter = SqlViewAdapter(connection_factory=sqlite_factory(db))
    with pytest.raises(IngestError) as excinfo:
        adapter.fetch("")
    assert "period" in str(excinfo.value)


def test_invalid_view_name_rejected(tmp_path: Path) -> None:
    db = tmp_path / "energy.sqlite3"
    make_db(db, CLEAN_ROWS)
    adapter = SqlViewAdapter(connection_factory=sqlite_factory(db), view_name="v; DROP TABLE x")
    with pytest.raises(IngestError) as excinfo:
        adapter.fetch("2026-10")
    assert "视图名不合法" in str(excinfo.value)
