"""能源平台 HTTP adapter 测试（Task 18）。

用 pytest_httpserver 本地协议替身（回环端口、threaded）覆盖七条路径：正常分页、
401、404、429、5xx、超时、分页中途断后断点续跑；并断言所有失败分支都带非零
error_code 与可读中文提示、绝不返回静默空列表，部分成功带 partial 标记。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from werkzeug.wrappers import Response

from energy_detect.ingest.base import (
    CHANNEL_HTTP,
    IngestError,
    PartialResult,
    PeriodNotSettled,
    RateLimited,
    Timeout,
    TokenExpired,
)
from energy_detect.ingest.http_adapter import (
    RECORDS_PATH,
    FileCheckpointStore,
    HttpMeterReadingAdapter,
    MemoryCheckpointStore,
)

TOKEN = "fake-test-token-not-real"


@pytest.fixture
def http_server():
    from pytest_httpserver import HTTPServer

    srv = HTTPServer(host="127.0.0.1", port=0, threaded=True)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def rec(meter_id: str, source_row: int, *, unit: str = "kWh", cum=100, period_val=20, mult=1,
        building: str = "住院部楼", dept: str = "一区", status: str = "正常", model: str = "DT862",
        read_ts: str = "2026-10-31") -> dict:
    return {
        "meter_id": meter_id, "building_code": building, "dept_code": dept, "unit": unit,
        "read_ts": read_ts, "cum_value": cum, "period_value": period_val, "multiplier": mult,
        "meter_model": model, "status": status, "source_row": source_row,
    }


def page(items: list[dict], next_cursor: str | None) -> dict:
    return {"items": items, "next_cursor": next_cursor}


def make_adapter(server, *, checkpoint=None, **kw) -> HttpMeterReadingAdapter:
    return HttpMeterReadingAdapter(
        base_url=server.url_for(""),
        token=TOKEN,
        checkpoint=checkpoint,
        max_retries=kw.pop("max_retries", 1),
        base_delay=0.0,
        sleep=lambda _s: None,
        timeout=kw.pop("timeout", 5.0),
        **kw,
    )


# ---------------------------------------------------------------------------
# 1. 正常分页
# ---------------------------------------------------------------------------


def test_normal_pagination(http_server) -> None:
    pages = [
        page([rec("E-1", 4), rec("E-2", 5), rec("W-1", 6, unit="m3")], "1"),
        page([rec("S-1", 7, unit="t"), rec("E-3", 8), rec("W-2", 9, unit="m3")], None),
    ]
    seen: list = []

    def handler(request):
        seen.append(request)
        cursor = request.args.get("cursor", "")
        idx = int(cursor) if cursor else 0
        return Response(json.dumps(pages[idx], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)

    store = MemoryCheckpointStore()
    with make_adapter(http_server, checkpoint=store) as adapter:
        result = adapter.fetch("2026-10")

    assert result.channel == CHANNEL_HTTP
    assert result.partial is False
    assert len(result.readings) == 6
    assert result.rejected_rows == []
    assert [r.source_row for r in result.readings] == [4, 5, 6, 7, 8, 9]
    # Authorization 头带 Bearer token
    assert all(r.headers.get("Authorization") == f"Bearer {TOKEN}" for r in seen)
    # 完整取完 → checkpoint 已清除
    assert store.load("2026-10|") is None


def test_pagination_sends_period_and_building(http_server) -> None:
    pages = [page([rec("E-1", 4)], None)]
    seen: list = []

    def handler(request):
        seen.append(request)
        return Response(json.dumps(pages[0], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server) as adapter:
        adapter.fetch("2026-10", building_code="住院部楼")
    assert seen[0].args.get("period") == "2026-10"
    assert seen[0].args.get("building_code") == "住院部楼"


# ---------------------------------------------------------------------------
# 2. 401 → TokenExpired
# ---------------------------------------------------------------------------


def test_401_raises_token_expired(http_server) -> None:
    def handler(request):
        return Response(json.dumps({"error": "token expired"}), status=401, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server) as adapter:
        with pytest.raises(TokenExpired) as excinfo:
            adapter.fetch("2026-10")
    assert excinfo.value.error_code == "INGEST_TOKEN_EXPIRED"
    assert "ENERGY_METER_TOKEN 已过期，去设置页更新凭据" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 3. 404 → PeriodNotSettled
# ---------------------------------------------------------------------------


def test_404_raises_period_not_settled(http_server) -> None:
    def handler(request):
        return Response(json.dumps({"error": "not settled"}), status=404, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server) as adapter:
        with pytest.raises(PeriodNotSettled) as excinfo:
            adapter.fetch("2026-10")
    assert excinfo.value.error_code == "INGEST_PERIOD_NOT_SETTLED"
    assert "该期间未结算" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. 429 → RateLimited（退避后仍限）；Retry-After 后恢复
# ---------------------------------------------------------------------------


def test_429_exhausts_to_rate_limited(http_server) -> None:
    def handler(request):
        return Response(
            json.dumps({"error": "slow down"}),
            status=429,
            mimetype="application/json",
            headers={"Retry-After": "0"},
        )

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server, max_retries=2) as adapter:
        with pytest.raises(RateLimited) as excinfo:
            adapter.fetch("2026-10")
    assert excinfo.value.error_code == "INGEST_RATE_LIMITED"
    assert "429" in str(excinfo.value)


def test_429_then_success_via_retry(http_server) -> None:
    pages = [page([rec("E-1", 4)], None)]
    state = {"attempts": 0}

    def handler(request):
        state["attempts"] += 1
        if state["attempts"] == 1:
            return Response("", status=429, headers={"Retry-After": "0"})
        return Response(json.dumps(pages[0], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server, max_retries=2) as adapter:
        result = adapter.fetch("2026-10")
    assert state["attempts"] == 2, "应在 429 后退避重试并成功"
    assert len(result.readings) == 1
    assert result.partial is False


# ---------------------------------------------------------------------------
# 5. 5xx → 重试上限后 PartialResult（首页失败、无已取回数据）
# ---------------------------------------------------------------------------


def test_5xx_first_page_raises_partial_result(http_server) -> None:
    def handler(request):
        return Response(json.dumps({"error": "boom"}), status=500, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server, max_retries=1) as adapter:
        with pytest.raises(PartialResult) as excinfo:
            adapter.fetch("2026-10")
    assert excinfo.value.error_code == "INGEST_PARTIAL_RESULT"
    assert "500" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 6. 超时 → Timeout
# ---------------------------------------------------------------------------


def test_timeout_raises(http_server) -> None:
    def handler(request):
        time.sleep(0.5)  # 慢响应：客户端超时
        return Response(json.dumps(page([rec("E-1", 4)], None)), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server, timeout=0.15, max_retries=1) as adapter:
        with pytest.raises(Timeout) as excinfo:
            adapter.fetch("2026-10")
    assert excinfo.value.error_code == "INGEST_TIMEOUT"
    assert "超时" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 7. 分页中途断 → partial 标记 + 断点续跑不重复不漏
# ---------------------------------------------------------------------------


def test_mid_pagination_break_then_resume(http_server, tmp_path: Path) -> None:
    pages = [
        page([rec("E-1", 4), rec("E-2", 5), rec("W-1", 6, unit="m3")], "1"),
        page([rec("S-1", 7, unit="t"), rec("E-3", 8), rec("W-2", 9, unit="m3")], None),
    ]
    state = {"fail_page1": True}

    def handler(request):
        cursor = request.args.get("cursor", "")
        idx = int(cursor) if cursor else 0
        if idx == 1 and state["fail_page1"]:
            return Response(json.dumps({"error": "boom"}), status=500, mimetype="application/json")
        return Response(json.dumps(pages[idx], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)

    ckpt_path = tmp_path / "ckpt.json"
    store = FileCheckpointStore(ckpt_path)

    # 第一段：页 0 成功、页 1 失败 → 部分成功
    with make_adapter(http_server, checkpoint=store) as adapter:
        partial = adapter.fetch("2026-10")
    assert partial.partial is True
    assert len(partial.readings) == 3
    assert partial.meta.get("error_code") == "INGEST_PARTIAL_RESULT"
    assert partial.meta.get("resumable") is True
    # checkpoint 已落盘，供续跑
    saved = store.load("2026-10|")
    assert saved is not None
    assert saved["next_cursor"] == "1"
    assert saved["count"] == 3

    # 第二段：修复后从 checkpoint 续跑 → 完整、不重复不漏
    state["fail_page1"] = False
    with make_adapter(http_server, checkpoint=store) as adapter:
        full = adapter.fetch("2026-10")
    assert full.partial is False
    assert len(full.readings) == 6
    rows = [r.source_row for r in full.readings]
    assert rows == sorted(rows)
    assert len(set(rows)) == 6, "续跑不得重复取回同一行"
    assert rows == [4, 5, 6, 7, 8, 9]
    # 完整取完 → checkpoint 清除
    assert store.load("2026-10|") is None


def test_partial_result_is_not_silent_empty_list(http_server) -> None:
    """部分成功必须带可见标记与错误码，绝不是静默空列表。"""
    pages = [page([rec("E-1", 4)], "1"), page([], None)]
    state = {"fail": True}

    def handler(request):
        cursor = request.args.get("cursor", "")
        idx = int(cursor) if cursor else 0
        if idx == 1 and state["fail"]:
            return Response("", status=503)
        return Response(json.dumps(pages[idx], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    store = MemoryCheckpointStore()
    with make_adapter(http_server, checkpoint=store) as adapter:
        result = adapter.fetch("2026-10")
    assert result.partial is True
    assert result.meta["error_code"]
    assert result.meta["error"]


def test_resume_reconstructs_rejected_rows(http_server, tmp_path: Path) -> None:
    """断点续跑时 checkpoint 里的被拒行必须还原成 RejectedRow（而非裸 dict）。"""
    pages = [
        page(
            [rec("E-1", 4), {"meter_id": "", "unit": "kWh", "source_row": 99}],  # 1 干净 + 1 脏
            "1",
        ),
        page([rec("E-2", 5)], None),
    ]
    state = {"fail_page1": True}

    def handler(request):
        cursor = request.args.get("cursor", "")
        idx = int(cursor) if cursor else 0
        if idx == 1 and state["fail_page1"]:
            return Response("", status=500)
        return Response(json.dumps(pages[idx], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    store = FileCheckpointStore(tmp_path / "ckpt.json")

    with make_adapter(http_server, checkpoint=store) as adapter:
        partial = adapter.fetch("2026-10")
    assert partial.partial is True
    assert len(partial.readings) == 1
    assert len(partial.rejected_rows) == 1

    state["fail_page1"] = False
    with make_adapter(http_server, checkpoint=store) as adapter:
        full = adapter.fetch("2026-10")
    assert full.partial is False
    assert len(full.readings) == 2
    assert len(full.rejected_rows) == 1
    from energy_detect.ingest.base import RejectedRow

    assert isinstance(full.rejected_rows[0], RejectedRow)
    assert full.rejected_rows[0].source_row == 99


# ---------------------------------------------------------------------------
# 边界：period 必填、token 缺失、脏记录被拒、无 source_row 回退
# ---------------------------------------------------------------------------


def test_empty_period_raises(http_server) -> None:
    with make_adapter(http_server) as adapter:
        with pytest.raises(IngestError) as excinfo:
            adapter.fetch("")
    assert "period" in str(excinfo.value)


def test_missing_token_raises(monkeypatch: pytest.MonkeyPatch, http_server) -> None:
    monkeypatch.delenv("ENERGY_METER_TOKEN", raising=False)
    adapter = HttpMeterReadingAdapter(base_url=http_server.url_for(""), token="", checkpoint=None)
    with pytest.raises(IngestError) as excinfo:
        adapter.fetch("2026-10")
    assert "ENERGY_METER_TOKEN" in str(excinfo.value)


def test_token_read_from_env(monkeypatch: pytest.MonkeyPatch, http_server) -> None:
    monkeypatch.setenv("ENERGY_METER_TOKEN", TOKEN)
    pages = [page([rec("E-1", 4)], None)]

    def handler(request):
        assert request.headers.get("Authorization") == f"Bearer {TOKEN}"
        return Response(json.dumps(pages[0], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    adapter = HttpMeterReadingAdapter(base_url=http_server.url_for(""), max_retries=0, base_delay=0.0)
    result = adapter.fetch("2026-10")
    assert len(result.readings) == 1


def test_dirty_record_rejected_with_source_row(http_server) -> None:
    pages = [
        page(
            [
                rec("E-1", 4),
                {"meter_id": "", "unit": "kWh", "source_row": 5},  # 表计编号为空 → 被拒
                {"meter_id": "E-2", "unit": "???", "source_row": 6},  # 单位无法识别 → 被拒
            ],
            None,
        )
    ]

    def handler(request):
        return Response(json.dumps(pages[0], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server) as adapter:
        result = adapter.fetch("2026-10")
    assert len(result.readings) == 1
    assert len(result.rejected_rows) == 2
    assert {rj.source_row for rj in result.rejected_rows} == {5, 6}


def test_record_without_source_row_uses_fallback(http_server) -> None:
    pages = [page([{"meter_id": "E-1", "unit": "kWh", "read_ts": "2026-10-31", "cum_value": 1, "period_value": 1}], None)]

    def handler(request):
        return Response(json.dumps(pages[0], ensure_ascii=False), status=200, mimetype="application/json")

    http_server.expect_request(RECORDS_PATH).respond_with_handler(handler)
    with make_adapter(http_server) as adapter:
        result = adapter.fetch("2026-10")
    assert len(result.readings) == 1
    assert result.readings[0].source_row >= 1
