"""三条入站 adapter 一致性 conformance 测试（Task 19）。

断言：
1. 同一份 6 条脱敏样例分别经文件投递 / 只读 SQL / 能源平台 HTTP 三条路，产出
   **完全相同**的 MeterReading 列表（逐字段相等，含 source_row / flags / 倍率），
   差异报告为空；
2. 失败路径回归：文件缺列与编码错、SQL 连不上 / 无权限 / 视图改名、HTTP 401 / 404 /
   429 / 5xx / 超时，每条至少一条断言错误码与可读提示文案；
3. 任一 adapter 失败时整批可观测报错，且**不把部分数据当完整批次落台账**
   （ledger 替身 + FetchResult.partial / 异常类型）。
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest
from werkzeug.wrappers import Response

from energy_detect.ingest.base import (
    DatabaseConnectError,
    EncodingError,
    MissingColumnError,
    PartialResult,
    PeriodNotSettled,
    PermissionDenied,
    RateLimited,
    Timeout,
    TokenExpired,
    ViewNotFound,
)
from energy_detect.ingest.conformance import diff_readings, diff_reading_lists
from energy_detect.ingest.file_adapter import FileMeterReadingAdapter
from energy_detect.ingest.http_adapter import RECORDS_PATH, HttpMeterReadingAdapter
from energy_detect.ingest.sql_adapter import SqlViewAdapter
from energy_detect.models import MeterReading

SAMPLES = Path(__file__).parent / "samples" / "conformance"
XLSX = SAMPLES / "meter-reading-conformance.xlsx"
SQLITE = SAMPLES / "energy-view-conformance.sqlite3"
HTTP_JSON = SAMPLES / "http-pages-conformance.json"
TOKEN = "fake-conformance-token"
PERIOD = "2026-10"


@pytest.fixture(scope="module", autouse=True)
def _ensure_fixtures() -> None:
    if not (XLSX.exists() and SQLITE.exists() and HTTP_JSON.exists()):
        pytest.skip("conformance 夹具缺失，请先运行 scripts/make_conformance_sample.py")


@pytest.fixture
def http_server():
    from pytest_httpserver import HTTPServer

    srv = HTTPServer(host="127.0.0.1", port=0, threaded=True)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def sorted_readings(readings):
    return sorted(readings, key=lambda r: (r.source_row, r.meter_id))


def sqlite_to_conformance_db():
    def factory(dsn, user, password):
        return sqlite3.connect(SQLITE)

    return factory


def pages_handler(pages, state=None):
    def handler(request):
        cursor = request.args.get("cursor", "")
        idx = int(cursor) if cursor else 0
        if state is not None and state.get("fail_page1") and idx == 1:
            return Response("", status=500)
        return Response(json.dumps(pages[idx], ensure_ascii=False), status=200, mimetype="application/json")

    return handler


# ---------------------------------------------------------------------------
# 1. 三形态逐字段一致
# ---------------------------------------------------------------------------


def test_three_adapters_produce_identical_readings(http_server) -> None:
    file_result = FileMeterReadingAdapter(XLSX).fetch(PERIOD)
    sql_result = SqlViewAdapter(connection_factory=sqlite_to_conformance_db()).fetch(PERIOD)

    pages = json.loads(HTTP_JSON.read_text(encoding="utf-8"))
    http_server.expect_request(RECORDS_PATH).respond_with_handler(pages_handler(pages))
    with HttpMeterReadingAdapter(
        base_url=http_server.url_for(""), token=TOKEN, max_retries=0, base_delay=0.0
    ) as adapter:
        http_result = adapter.fetch(PERIOD)

    assert len(file_result.readings) == 6
    assert len(sql_result.readings) == 6
    assert len(http_result.readings) == 6
    assert not file_result.rejected_rows
    assert not sql_result.rejected_rows
    assert not http_result.rejected_rows

    f, s, h = (sorted_readings(r.readings) for r in (file_result, sql_result, http_result))

    # 差异报告为空（逐字段，含 source_row / flags / 倍率）
    assert diff_reading_lists(f, s) == []
    assert diff_reading_lists(f, h) == []
    assert diff_reading_lists(s, h) == []
    # 列表整体相等
    assert f == s == h

    # source_row 三形态对齐到物理行 4–9
    assert [r.source_row for r in f] == [4, 5, 6, 7, 8, 9]
    # 末行倍率缺失 → 三形态都标 metric_unset 且 multiplier=1.0
    for readings in (f, s, h):
        last = next(r for r in readings if r.source_row == 9)
        assert last.multiplier == 1.0
        assert last.flags == ("metric_unset",)
    # 单位 / 计量类型归一一致
    assert {r.unit for r in f} == {"kWh", "m3", "t"}
    assert {r.energy_type for r in f} == {"electric", "water", "steam"}


def test_diff_readings_detects_single_field_divergence() -> None:
    """diff 机制自检：人为改一个字段必须能逐字段指出。"""
    base = sorted_readings(FileMeterReadingAdapter(XLSX).fetch(PERIOD).readings)
    row = base[1]
    mutated = MeterReading(
        meter_id=row.meter_id,
        building_code=row.building_code,
        dept_code=row.dept_code,
        energy_type=row.energy_type,
        unit=row.unit,
        read_ts=row.read_ts,
        cum_value=row.cum_value,
        period_value=row.period_value,
        multiplier=2.0,  # 与文件侧 1.0 不同
        meter_model=row.meter_model,
        status=row.status,
        source_row=row.source_row,
        flags=row.flags,
    )
    diffs = diff_readings(mutated, row)
    assert len(diffs) == 1
    assert diffs[0].field == "multiplier"
    assert diffs[0].left == 2.0
    assert diffs[0].right == 1.0
    twin = list(base)
    twin[1] = mutated
    assert diff_reading_lists(twin, base), "差异非空即判不一致"


# ---------------------------------------------------------------------------
# 2. 失败路径回归（每条断言错误码 + 可读文案）
# ---------------------------------------------------------------------------


def test_file_missing_column_regression(tmp_path: Path) -> None:
    bad = tmp_path / "缺列.csv"
    bad.write_text("楼栋,科室,表计编号\n住院部,一区,E-1\n", encoding="utf-8")
    with pytest.raises(MissingColumnError) as ei:
        FileMeterReadingAdapter(bad).fetch(PERIOD)
    assert ei.value.error_code == "INGEST_MISSING_COLUMN"
    assert "缺少必需列" in str(ei.value)


def test_file_encoding_error_regression(tmp_path: Path) -> None:
    bad = tmp_path / "坏编码.csv"
    bad.write_bytes(b"\xff\xfe\x00\x81\x40\x81")
    with pytest.raises(EncodingError) as ei:
        FileMeterReadingAdapter(bad).fetch(PERIOD)
    assert ei.value.error_code == "INGEST_ENCODING"
    assert "坏编码.csv" in str(ei.value)


def test_sql_connect_failure_regression(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENERGY_DB_DSN", "dbhost.internal:1521/ENERGY")
    monkeypatch.setenv("ENERGY_DB_PASSWORD", "top-secret-pw")

    def bad_factory(dsn, user, password):
        raise sqlite3.OperationalError(f"connect failed, password={password}")

    adapter = SqlViewAdapter(connection_factory=bad_factory)
    with pytest.raises(DatabaseConnectError) as ei:
        adapter.fetch(PERIOD)
    assert ei.value.error_code == "INGEST_DB_CONNECT"
    assert "dbhost.internal" in str(ei.value)
    assert "top-secret-pw" not in str(ei.value)


def test_sql_no_permission_regression() -> None:
    class DeniedCursor:
        def execute(self, sql, args=None):
            raise sqlite3.OperationalError("permission denied for view")

    class DeniedConn:
        def cursor(self):
            return DeniedCursor()

        def close(self):
            pass

    adapter = SqlViewAdapter(connection_factory=lambda d, u, p: DeniedConn())
    with pytest.raises(PermissionDenied) as ei:
        adapter.fetch(PERIOD)
    assert ei.value.error_code == "INGEST_PERMISSION_DENIED"
    assert "只读账号缺 SELECT 权限，请信息科授予视图读权限" in str(ei.value)


def test_sql_view_renamed_regression() -> None:
    adapter = SqlViewAdapter(
        connection_factory=sqlite_to_conformance_db(), view_name="v_energy_meter_reading_renamed"
    )
    with pytest.raises(ViewNotFound) as ei:
        adapter.fetch(PERIOD)
    assert ei.value.error_code == "INGEST_VIEW_NOT_FOUND"
    assert "v_energy_meter_reading_renamed" in str(ei.value)


def _fail_adapter(server, status, *, timeout=5.0, sleep_ms=0, max_retries=1):
    def handler(request):
        if sleep_ms:
            time.sleep(sleep_ms / 1000.0)
        return Response("", status=status)

    server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    return HttpMeterReadingAdapter(
        base_url=server.url_for(""), token=TOKEN, max_retries=max_retries, base_delay=0.0, timeout=timeout
    )


def test_http_401_regression(http_server) -> None:
    with _fail_adapter(http_server, 401) as adapter:
        with pytest.raises(TokenExpired) as ei:
            adapter.fetch(PERIOD)
    assert ei.value.error_code == "INGEST_TOKEN_EXPIRED"
    assert "ENERGY_METER_TOKEN 已过期，去设置页更新凭据" in str(ei.value)


def test_http_404_regression(http_server) -> None:
    with _fail_adapter(http_server, 404) as adapter:
        with pytest.raises(PeriodNotSettled) as ei:
            adapter.fetch(PERIOD)
    assert ei.value.error_code == "INGEST_PERIOD_NOT_SETTLED"
    assert "该期间未结算" in str(ei.value)


def test_http_429_regression(http_server) -> None:
    with _fail_adapter(http_server, 429) as adapter:
        with pytest.raises(RateLimited) as ei:
            adapter.fetch(PERIOD)
    assert ei.value.error_code == "INGEST_RATE_LIMITED"
    assert "429" in str(ei.value)


def test_http_5xx_regression(http_server) -> None:
    with _fail_adapter(http_server, 500) as adapter:
        with pytest.raises(PartialResult) as ei:
            adapter.fetch(PERIOD)
    assert ei.value.error_code == "INGEST_PARTIAL_RESULT"
    assert "500" in str(ei.value)


def test_http_timeout_regression(http_server) -> None:
    with _fail_adapter(http_server, 200, timeout=0.15, sleep_ms=500) as adapter:
        with pytest.raises(Timeout) as ei:
            adapter.fetch(PERIOD)
    assert ei.value.error_code == "INGEST_TIMEOUT"
    assert "超时" in str(ei.value)


# ---------------------------------------------------------------------------
# 3. 失败 / 部分成功时不把部分数据当完整批次落台账
# ---------------------------------------------------------------------------


class LedgerStub:
    """ledger 替身：记录被写入的读数条数，验证跑批门控。"""

    def __init__(self) -> None:
        self.written: list[tuple[str, int]] = []

    def upsert_readings(self, readings, channel: str = "") -> int:
        items = list(readings)
        self.written.append((channel, len(items)))
        return len(items)


def commit_if_complete(result, ledger: LedgerStub) -> bool:
    """调用方纪律：仅当拿到完整 FetchResult 才落台账；partial 一律拒绝。"""
    if result.partial:
        return False
    ledger.upsert_readings(result.readings, channel=result.channel)
    return True


def test_partial_and_failure_never_reach_ledger(http_server) -> None:
    ledger = LedgerStub()

    # 完整成功（文件投递）→ 落台账 6 条
    full = FileMeterReadingAdapter(XLSX).fetch(PERIOD)
    assert commit_if_complete(full, ledger) is True
    assert ledger.written == [("file", 6)]

    # HTTP 分页中途断 → partial=True → 门控拒绝落库
    pages = json.loads(HTTP_JSON.read_text(encoding="utf-8"))
    state = {"fail_page1": True}
    http_server.expect_request(RECORDS_PATH).respond_with_handler(pages_handler(pages, state))
    with HttpMeterReadingAdapter(
        base_url=http_server.url_for(""), token=TOKEN, max_retries=0, base_delay=0.0
    ) as adapter:
        partial = adapter.fetch(PERIOD)
    assert partial.partial is True
    assert len(partial.readings) == 3
    before = len(ledger.written)
    assert commit_if_complete(partial, ledger) is False
    assert len(ledger.written) == before, "部分数据不得落台账"

    # HTTP 401 → 异常 → 整批可观测报错，不落库
    http_server.clear_all_handlers()
    http_server.expect_request(RECORDS_PATH).respond_with_handler(
        lambda request: Response("", status=401)
    )
    with HttpMeterReadingAdapter(
        base_url=http_server.url_for(""), token=TOKEN, max_retries=0, base_delay=0.0
    ) as adapter2:
        with pytest.raises(TokenExpired):
            adapter2.fetch(PERIOD)
    assert len(ledger.written) == before, "失败批次不得落台账"
