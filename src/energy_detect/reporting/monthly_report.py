"""月度节能量核查报表（Task 42，院办节能考核岗只读知会）。

把本月的异常条数、涉及表计数、节能量估算区间、坏表挂账与上期对比整理成
一页可导出的报表（spec.md「目标岗位」：院办节能考核岗只读知会）。

纪律：

- **只消费台账已落库的判定与回执，不重新判定**：本模块从 verdict / ticket /
  receipt 表读取，不调用判定内核、不跑金标准对拍；
- **报表只计已确认落库的判定**：异常条数只计 ``outcome='anomaly'``，坏表
  挂账只计 ``outcome='known_fault'``；normal / abstained 判定不进报表数字；
- **节能量估算必须标注口径与数据来源**，给区间不写精确值（估算非实测）；
  无法估算时留空（None）并把原因写进三秒说明；
- **上期对比在无上期数据时不报错**：previous_period 缺省或台账无上期判定
  → previous_comparison=None，原因写进三秒说明；
- **三秒说明**：summary_line 一页看清本月核查进度与重点表计。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

from ..ledger import Ledger
from ..models import CN_TZ

__all__ = ["MonthlyReport", "build_monthly_report", "export_monthly_report"]

#: 已派单口径：verdict.state ∈ 这三态（状态机主链，closure/state.py）
_DISPATCHED_STATES = ("dispatched", "inspected", "closed")

#: 节能量估算区间系数（下界 = 总偏离量 × 50%，上界 = 100%；估算非实测）
_SAVING_LOW_FACTOR = 0.5
_SAVING_HIGH_FACTOR = 1.0


@dataclass(frozen=True)
class MonthlyReport:
    """月度报表数据（一页看清本月核查进度与重点表计）。"""

    period: str
    anomaly_count: int          #: 本期异常条数（outcome=anomaly 判定数）
    meters_affected: int        #: 涉及表计数
    building_distribution: dict  #: 按楼栋分布 {楼栋: 条数}
    fault_count: int            #: 坏表挂账数（known_fault）
    dispatched_count: int       #: 已派单数（state ∈ dispatched/inspected/closed）
    closed_count: int           #: 已结案数
    energy_saving_estimate: str | None  #: 节能量估算区间（带口径标注）或 None+原因
    previous_comparison: str | None     #: 与上期对比（无上期数据时 None + 说明）
    summary_line: str           #: 三秒说明


# ---------------------------------------------------------------------------
# 台账读取（只读 SELECT）
# ---------------------------------------------------------------------------


def _verdict_rows(ledger: Ledger, period: str) -> list[dict[str, Any]]:
    conn = ledger.connect()
    with ledger._lock:  # noqa: SLF001 - 与台账查询同锁，读一致性
        rows = conn.execute(
            "SELECT * FROM verdict WHERE period=? ORDER BY meter_id, id",
            (period,),
        ).fetchall()
    return [dict(r) for r in rows]


def _count_by_outcome(rows: list[dict[str, Any]], outcome: str) -> int:
    return sum(1 for r in rows if r.get("outcome") == outcome)


def _states_in(rows: list[dict[str, Any]], states: tuple[str, ...]) -> int:
    return sum(1 for r in rows if r.get("state") in states)


def _top_meter(rows: list[dict[str, Any]]) -> tuple[str, str]:
    """重点表计：异常判定中 |偏离幅度| 最大的一条（无则空）。"""
    anomalies = [r for r in rows if r.get("outcome") == "anomaly"]
    if not anomalies:
        return "", ""
    best = max(anomalies, key=lambda r: abs(r.get("dev_ratio") or 0.0))
    dev = best.get("dev_ratio")
    dev_text = f"{dev:+.1%}" if dev is not None else "—"
    return str(best["meter_id"]), dev_text


# ---------------------------------------------------------------------------
# 节能量估算（区间 + 口径标注，不写精确值）
# ---------------------------------------------------------------------------


def _estimate_saving(rows: list[dict[str, Any]]) -> tuple[str | None, str]:
    """节能量估算：异常候选偏离量（|本期值 − 基线均值|）按单位汇总取区间。

    返回 (估算串 | None, 留空原因)。无法估算时返回 None + 原因（不报错）。
    """
    totals: dict[str, float] = {}
    estimable = 0
    for r in rows:
        if r.get("outcome") != "anomaly":
            continue
        current, baseline = r.get("current_value"), r.get("baseline_mean")
        unit = (r.get("unit") or "").strip()
        if current is None or baseline is None or not unit or baseline <= 0:
            continue
        amount = abs(float(current) - float(baseline))
        if amount <= 0:
            continue
        estimable += 1
        totals[unit] = totals.get(unit, 0.0) + amount
    if estimable == 0:
        return None, "本期无可估算的异常候选（无带偏离量与基线的 anomaly 判定）"
    parts = []
    for unit in sorted(totals):
        total = totals[unit]
        low = total * _SAVING_LOW_FACTOR
        high = total * _SAVING_HIGH_FACTOR
        parts.append(f"{low:,.0f}–{high:,.0f} {unit}")
    estimate = (
        "估算节能量区间 " + "；".join(parts)
        + f"（口径：异常候选偏离幅度 × 基线用量，区间取总偏离量的 "
        + f"{_SAVING_LOW_FACTOR:.0%}–{_SAVING_HIGH_FACTOR:.0%}；"
        + "数据来源：台账 verdict 表，估算非实测）"
    )
    return estimate, ""


# ---------------------------------------------------------------------------
# 上期对比（无上期数据时 None + 说明，不报错）
# ---------------------------------------------------------------------------


def _compare_previous(ledger: Ledger, period: str, previous_period: str | None,
                      rows: list[dict[str, Any]]) -> tuple[str | None, str]:
    """返回 (对比串 | None, 说明)。previous_period 缺省或无上期判定 → None。"""
    if not previous_period:
        return None, "未指定上期，不生成对比"
    prev_rows = _verdict_rows(ledger, previous_period)
    prev_anomaly = _count_by_outcome(prev_rows, "anomaly")
    prev_fault = _count_by_outcome(prev_rows, "known_fault")
    if not prev_rows:
        return None, f"台账无上期（{previous_period}）判定数据，不生成对比"
    cur_anomaly = _count_by_outcome(rows, "anomaly")
    cur_fault = _count_by_outcome(rows, "known_fault")
    delta = cur_anomaly - prev_anomaly
    trend = "持平" if delta == 0 else (f"增加 {delta} 条" if delta > 0 else f"减少 {-delta} 条")
    comparison = (
        f"上期 {previous_period}：异常 {prev_anomaly} 条 / 坏表挂账 {prev_fault} 条；"
        f"本期 {period}：异常 {cur_anomaly} 条 / 坏表挂账 {cur_fault} 条，"
        f"异常条数较上期{trend}"
    )
    return comparison, ""


# ---------------------------------------------------------------------------
# Task 42 主入口
# ---------------------------------------------------------------------------


def build_monthly_report(ledger: Ledger, period: str,
                         previous_period: str | None = None) -> MonthlyReport:
    """月度报表数据组装——只消费台账已落库的判定与回执，不重新判定。

    - 异常条数 / 涉及表计数 / 楼栋分布：verdict 表 ``outcome='anomaly'``；
    - 坏表挂账数：``outcome='known_fault'``（与异常不混计）；
    - 已派单 / 已结案：verdict.state ∈ dispatched/inspected/closed / =closed；
    - 节能量估算：区间 + 口径与数据来源标注；无法估算 → None + 原因；
    - 上期对比：previous_period 无数据 → None + 说明，不报错。
    """
    rows = _verdict_rows(ledger, period)
    anomaly_rows = [r for r in rows if r.get("outcome") == "anomaly"]
    anomaly_count = len(anomaly_rows)
    meters_affected = len({r["meter_id"] for r in anomaly_rows})
    distribution = Counter(r.get("building_code") or "（未绑定楼栋）" for r in anomaly_rows)
    building_distribution = dict(
        sorted(distribution.items(), key=lambda kv: (-kv[1], kv[0]))
    )
    fault_count = _count_by_outcome(rows, "known_fault")
    dispatched_count = _states_in(rows, _DISPATCHED_STATES)
    closed_count = _states_in(rows, ("closed",))

    estimate, estimate_note = _estimate_saving(rows)
    comparison, comparison_note = _compare_previous(ledger, period, previous_period, rows)
    top_meter, top_dev = _top_meter(rows)

    summary_parts = [
        f"{period} 核查进度：异常 {anomaly_count} 条（涉及 {meters_affected} 块表计），"
        f"已派单 {dispatched_count} / 已结案 {closed_count}，坏表挂账 {fault_count} 条"
    ]
    summary_parts.append(
        f"重点表计：{top_meter}（偏离 {top_dev}）" if top_meter else "重点表计：本期无"
    )
    empty_notes = [n for n in (estimate_note, comparison_note) if n]
    if empty_notes:
        summary_parts.append("；".join(empty_notes))
    summary_line = "。".join(summary_parts) + "。"

    return MonthlyReport(
        period=period,
        anomaly_count=anomaly_count,
        meters_affected=meters_affected,
        building_distribution=building_distribution,
        fault_count=fault_count,
        dispatched_count=dispatched_count,
        closed_count=closed_count,
        energy_saving_estimate=estimate,
        previous_comparison=comparison,
        summary_line=summary_line,
    )


def export_monthly_report(report: MonthlyReport, out_dir: str | Path) -> Path:
    """报表页导出（xlsx + csv），文件名含期间与生成时间。

    返回 xlsx 路径；同名 csv（utf-8-sig）与其并排生成。内容只由报表数据
    决定（生成时间只进文件名）。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    distribution_text = "、".join(
        f"{k} {v} 条" for k, v in report.building_distribution.items()
    ) or "（无）"
    note_text = "；".join(
        n for n in (
            "" if report.energy_saving_estimate else "节能量无法估算",
            "" if report.previous_comparison else "上期对比未生成",
        ) if n
    )
    rows = [
        ("期间", report.period),
        ("异常条数", str(report.anomaly_count)),
        ("涉及表计数", str(report.meters_affected)),
        ("楼栋分布", distribution_text),
        ("坏表挂账数", str(report.fault_count)),
        ("已派单数", str(report.dispatched_count)),
        ("已结案数", str(report.closed_count)),
        ("节能量估算", report.energy_saving_estimate or f"（无法估算：{note_text or '见三秒说明'}）"),
        ("上期对比", report.previous_comparison or f"（未生成：{note_text or '见三秒说明'}）"),
        ("三秒说明", report.summary_line),
    ]
    frame = pd.DataFrame(rows, columns=["项目", "内容"])
    stamp = datetime.now(CN_TZ).strftime("%Y%m%dT%H%M")
    xlsx_path = out / f"monthly-report-{report.period}-{stamp}.xlsx"
    csv_path = out / f"monthly-report-{report.period}-{stamp}.csv"
    frame.to_csv(csv_path, index=False, encoding="utf-8-sig")
    with pd.ExcelWriter(xlsx_path, engine="openpyxl") as writer:
        frame.to_excel(writer, index=False, sheet_name="月度报表")
    return xlsx_path
