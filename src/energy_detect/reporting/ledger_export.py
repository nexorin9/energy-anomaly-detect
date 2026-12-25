"""异常清单 + 坏表挂账清单导出（Task 41）。

巡检班拿异常清单去现场，院办拿坏表挂账清单做设备台账（spec.md「目标岗位」）。
导出是**可核对产物**：字段与核查单口径一致，且能按表计 / 期间回查。

纪律：

- **从台账消费，不重新判定**：异常清单只取 verdict 表 ``outcome='anomaly'``
  的已落库判定；坏表清单只取 ``outcome='known_fault'`` 的判定。候选原因 /
  next_checks 从判定关联的 ticket 表取（无 ticket 时留空并标注）；
- **坏表与异常不混表**：两个独立导出（:func:`export_anomaly_list` /
  :func:`export_fault_list`），列结构不同（:data:`ANOMALY_COLUMNS` /
  :data:`FAULT_COLUMNS`）；
- **可复现**：同一期间重复导出内容一致——内容只由台账数据决定，生成时间
  只进文件名不进内容（csv / xlsx 数据行确定性，行序按 meter_id + id 固定）；
- **不伪造字段**：verdict 表无窗口字段，窗口起止优先取关联 ticket 的
  window_start/window_end，其次从 evidence_rows 首末 ts 推导，两者皆无时
  标注「无证据行」；坏表类型 / 命中判据 / 首次命中期取自 verdict 关联的
  audit 判定链（``action='verdict'`` 的 detail.fault_type 与 reason）与
  verdict 表自身，台账没有的不编造。

xlsx 用 pandas + openpyxl 写出；csv 用 ``utf-8-sig``（Excel 中文兼容）。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from ..ledger import Ledger
from ..models import CN_TZ

__all__ = [
    "ANOMALY_COLUMNS",
    "FAULT_COLUMNS",
    "export_anomaly_list",
    "export_fault_list",
]

#: 异常清单列（顺序即导出表头顺序，测试逐字比对）
ANOMALY_COLUMNS: tuple[str, ...] = (
    "表计", "楼栋", "科室", "期间", "窗口起", "窗口止", "偏离幅度",
    "方向", "形态", "候选原因", "next_checks", "证据行数", "detector_plan",
)

#: 坏表挂账清单列（与异常清单独立，不混表）
FAULT_COLUMNS: tuple[str, ...] = ("表计", "坏表类型", "命中判据", "首次命中期", "挂账状态")

#: 无 ticket / 无留痕时的占位标注（留空并标注，不伪造内容）
_NO_TICKET = "（无核查单）"
_NO_PLAN = "（无留痕）"

_DIRECTION_LABELS = {"high": "偏高", "low": "偏低"}

#: 坏表挂账状态（verdict.state 字面量 → 台账口径中文；known_fault 为终态）
_FAULT_STATE_LABELS = {"known_fault": "已知异常·挂账"}


# ---------------------------------------------------------------------------
# 台账读取（只读 SELECT；verdict 表无按 outcome 枚举的公开查询，故直连）
# ---------------------------------------------------------------------------


def _query_verdict_rows(ledger: Ledger, outcome: str, period: str) -> list[dict[str, Any]]:
    """按 outcome + period 取 verdict 行（行序 meter_id + id 固定，保证可复现）。"""
    conn = ledger.connect()
    with ledger._lock:  # noqa: SLF001 - 与台账查询同锁，读一致性
        rows = conn.execute(
            "SELECT * FROM verdict WHERE outcome=? AND period=? ORDER BY meter_id, id",
            (outcome, period),
        ).fetchall()
    return [dict(r) for r in rows]


def _query_ticket_row(ledger: Ledger, meter_id: str, period: str) -> dict[str, Any] | None:
    """取判定关联的核查单（ticket 表按 meter_id + period；多张取最早一张）。"""
    conn = ledger.connect()
    with ledger._lock:  # noqa: SLF001
        row = conn.execute(
            "SELECT * FROM ticket WHERE meter_id=? AND period=? ORDER BY id LIMIT 1",
            (meter_id, period),
        ).fetchone()
    return dict(row) if row else None


def _parse_json(text: str | None, fallback: Any) -> Any:
    if not text:
        return fallback
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return fallback


def _window_from_row(row: dict[str, Any], ticket: dict[str, Any] | None) -> tuple[str, str]:
    """窗口起止：ticket 有则用 ticket 口径；否则从 evidence_rows 首末 ts 推导。"""
    if ticket:
        start = (ticket.get("window_start") or "").strip()
        end = (ticket.get("window_end") or "").strip()
        if start and end:
            return start, end
    evidence = _parse_json(row.get("evidence_rows"), [])
    if evidence:
        return str(evidence[0]["ts"])[:10], str(evidence[-1]["ts"])[:10]
    return "（无证据行）", "（无证据行）"


def _format_detector_plan(plan: Any) -> str:
    """detector_plan → ``detector_name(contamination, source)`` 可读串。"""
    if not isinstance(plan, dict) or not plan:
        return _NO_PLAN
    name = plan.get("detector_name", "")
    contamination = plan.get("contamination", "")
    source = plan.get("source", "")
    return f"{name}({contamination}, {source})"


def _timestamp() -> str:
    return datetime.now(CN_TZ).strftime("%Y%m%dT%H%M")


def _write_both(out_dir: str | Path, stem: str, rows: list[dict[str, Any]],
                columns: tuple[str, ...], sheet_name: str) -> Path:
    """同一数据写 xlsx + csv 两版（csv utf-8-sig），返回 xlsx 路径。

    数据行只由 ``rows`` 决定：同期间重复导出内容一致（生成时间只进文件名）。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(rows, columns=list(columns))
    xlsx_path = out / f"{stem}.xlsx"
    csv_path = out / f"{stem}.csv"
    frame.to_csv(csv_path, index=False, encoding="utf-8-sig")
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        frame.to_excel(writer, index=False, sheet_name=sheet_name)
    return xlsx_path


# ---------------------------------------------------------------------------
# Task 41 主入口
# ---------------------------------------------------------------------------


def export_anomaly_list(ledger: Ledger, period: str, out_dir: str | Path) -> Path:
    """异常清单导出（xlsx + csv 两版）。

    从台账 verdict 表消费 ``outcome=anomaly`` 的已落库判定（不重新判定）；
    候选原因 / next_checks 从判定关联的 ticket 表取（无 ticket 时留空并
    标注「（无核查单）」）；detector_plan 序列化为
    ``detector_name(contamination, source)`` 可读串。

    文件名 ``anomaly-list-<期间>-<生成时间>.xlsx``（生成时间只进文件名）。
    返回 xlsx 路径；同名 csv 与其并排生成。
    """
    rows: list[dict[str, Any]] = []
    for row in _query_verdict_rows(ledger, "anomaly", period):
        ticket = _query_ticket_row(ledger, row["meter_id"], period)
        window_start, window_end = _window_from_row(row, ticket)
        dev_ratio = row.get("dev_ratio")
        deviation = f"{dev_ratio:+.1%}" if dev_ratio is not None else ""
        direction = _DIRECTION_LABELS.get((row.get("direction") or "").strip().lower(),
                                          row.get("direction") or "")
        hypothesis = _parse_json(ticket.get("hypothesis"), []) if ticket else []
        next_checks = _parse_json(ticket.get("next_checks"), []) if ticket else []
        plan = _parse_json(row.get("detector_plan"), None)
        if plan is None and ticket:
            plan = _parse_json(ticket.get("detector_plan"), None)
        evidence = _parse_json(row.get("evidence_rows"), [])
        rows.append(
            {
                "表计": row["meter_id"],
                "楼栋": row.get("building_code", ""),
                "科室": row.get("dept_code", ""),
                "期间": row["period"],
                "窗口起": window_start,
                "窗口止": window_end,
                "偏离幅度": deviation,
                "方向": direction,
                "形态": row.get("shape", ""),
                "候选原因": "；".join(hypothesis) if hypothesis else _NO_TICKET,
                "next_checks": "；".join(next_checks) if next_checks else _NO_TICKET,
                "证据行数": str(len(evidence)),
                "detector_plan": _format_detector_plan(plan),
            }
        )
    return _write_both(out_dir, f"anomaly-list-{period}-{_timestamp()}",
                       rows, ANOMALY_COLUMNS, "异常清单")


def export_fault_list(ledger: Ledger, period: str, out_dir: str | Path) -> Path:
    """坏表挂账清单导出：表计 / 坏表类型 / 命中判据 / 首次命中期 / 挂账状态。

    从台账消费 ``outcome=known_fault`` 的判定；坏表类型与命中判据取判定
    关联的 audit 判定链（``action='verdict'`` 记录的 ``detail.fault_type``
    与 reason 文案），首次命中期取该表计 known_fault 判定的最早期间——
    台账没有的字段不伪造（无 audit 记录时标注「（无审计记录）」）。

    与异常清单**不混表**（独立导出、列结构不同）。文件名
    ``fault-list-<期间>-<生成时间>.xlsx``；返回 xlsx 路径。
    """
    rows: list[dict[str, Any]] = []
    for row in _query_verdict_rows(ledger, "known_fault", period):
        meter_id = row["meter_id"]
        audits = ledger.query_audit(meter_id=meter_id, period=period, action="verdict")
        fault_type, criterion = "", ""
        for audit in audits:  # query_audit 按 ts, id 升序；取最后一条（最新）
            detail = audit.detail if isinstance(audit.detail, dict) else {}
            if detail.get("outcome") == "known_fault" or detail.get("fault_type"):
                fault_type = detail.get("fault_type", "") or fault_type
                criterion = audit.reason or criterion
        if not audits:
            fault_type, criterion = "", ""
        conn = ledger.connect()
        with ledger._lock:  # noqa: SLF001
            first_row = conn.execute(
                "SELECT MIN(period) AS p FROM verdict "
                "WHERE meter_id=? AND outcome='known_fault'",
                (meter_id,),
            ).fetchone()
        first_hit = (first_row["p"] if first_row and first_row["p"] else period)
        state = row.get("state", "")
        rows.append(
            {
                "表计": meter_id,
                "坏表类型": fault_type or "（无审计记录）",
                "命中判据": criterion or "（无审计记录）",
                "首次命中期": first_hit,
                "挂账状态": _FAULT_STATE_LABELS.get(state, state),
            }
        )
    return _write_both(out_dir, f"fault-list-{period}-{_timestamp()}",
                       rows, FAULT_COLUMNS, "坏表挂账清单")