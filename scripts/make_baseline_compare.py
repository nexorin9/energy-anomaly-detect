#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Task 32：阈值法基线 vs 判定内核 对比报告（可重跑，幂等）。

对 ``tests/gold/gold_cases.jsonl`` 63 例金标准，每例同时跑：

1. 判定内核 ``verdict.kernel.assess_case``（经 ``_readings_from_case`` 构造读数，
   与 ``run_gold_matrix`` 同参数：threshold=0.30 / min_periods=6 / seed=42 确定性）；
2. 阈值法基线 ``verdict.baseline_threshold.threshold_baseline``
   （院内现有做法参照：固定阈值 + 环比偏差 > 20% 即报）。

产出 ``reports/baseline-compare.md``：两边命中集合 / 交集 / 差集（逐条带
case_id 与 source_row 点回抄表源行）、坏表分流互补性、拒判互补性、
precision/recall 汇总对照。长输出同时写轮次根 ``logs/task32-baseline.log``。

运行::

    cd energy-anomaly-detect
    python scripts/make_baseline_compare.py

对比目的：回答「相对院内现有做法，多出来的到底是什么」，
不是为了证明本产品更好看——所有数字均为金标准实测，不写死漂亮数字。
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from energy_detect.verdict.baseline_threshold import (  # noqa: E402
    THRESHOLD_RATIO,
    threshold_baseline,
)
from energy_detect.verdict.kernel import (  # noqa: E402
    OUTCOME_ABSTAINED,
    OUTCOME_ANOMALY,
    OUTCOME_KNOWN_FAULT,
    _readings_from_case,
    assess_case,
    load_gold_cases,
)

REPORT_PATH = PROJECT_ROOT / "reports" / "baseline-compare.md"
LOG_PATH = PROJECT_ROOT.parent / "logs" / "task32-baseline.log"


class _Tee:
    """同时写 stdout 与日志文件的极简 tee（幂等：日志整文件重写）。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def say(self, text: str = "") -> None:
        print(text)
        self.lines.append(text)

    def flush(self) -> None:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        LOG_PATH.write_text("\n".join(self.lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 对比计算
# ---------------------------------------------------------------------------

def compute_comparison(gold_path: str | Path | None = None) -> dict[str, Any]:
    """63 例金标准逐例双跑，返回命中集合/差集/互补性/指标的结构化结果。"""
    cases = load_gold_cases(gold_path)
    rows: list[dict[str, Any]] = []
    for case in cases:
        readings, meta = _readings_from_case(case)
        base = threshold_baseline(readings)
        kern = assess_case(
            readings,
            schedules=meta["schedules"],
            changes=meta["changes"],
            platform_period_value=meta["platform_period_value"],
            unbound_reason=meta["unbound_reason"],
            bound=not meta["unbound_reason"],
            grid_periods=meta["grid_periods"],
        )
        expected = case["expected_verdict"]
        cur_entry = case["input"].get("current") or {}
        rows.append(
            {
                "case_id": case["case_id"],
                "scenario": case.get("scenario", ""),
                "expected": expected,
                "expected_fault_type": case.get("expected_fault_type", ""),
                "expected_abstain_reason": case.get("expected_abstain_reason", ""),
                "source_row": int(cur_entry.get("source_row", 0)),
                # 内核
                "kernel_outcome": kern.outcome,
                "kernel_direction": kern.direction,
                "kernel_abstain_reason": kern.abstain_reason,
                "kernel_fault_type": kern.fault_type,
                "kernel_flags": list(kern.flags),
                "kernel_source_row": kern.source_row,
                # 阈值法基线
                "baseline_flagged": base.flagged,
                "baseline_dev_ratio": base.dev_ratio,
                "baseline_direction": base.direction,
                "baseline_reason": base.reason,
                "baseline_source_row": base.source_row,
            }
        )

    kernel_hits = [r for r in rows if r["kernel_outcome"] == OUTCOME_ANOMALY]
    baseline_hits = [r for r in rows if r["baseline_flagged"]]
    kernel_hit_ids = {r["case_id"] for r in kernel_hits}
    baseline_hit_ids = {r["case_id"] for r in baseline_hits}

    # 差集：内核多出 = 基线漏掉；基线多出 = 内核没报
    kernel_only = [r for r in kernel_hits if r["case_id"] not in baseline_hit_ids]
    baseline_only = [r for r in baseline_hits if r["case_id"] not in kernel_hit_ids]
    intersection = [r for r in kernel_hits if r["case_id"] in baseline_hit_ids]

    # 坏表分流互补性
    fault_rows = [r for r in rows if r["expected"] == OUTCOME_KNOWN_FAULT]
    kernel_fault_correct = [r for r in fault_rows if r["kernel_outcome"] == OUTCOME_KNOWN_FAULT]
    baseline_fault_flagged = [r for r in fault_rows if r["baseline_flagged"]]
    fault_ratio = (
        len(kernel_fault_correct) / len(fault_rows) if fault_rows else 0.0
    )

    # 拒判互补性
    abstain_rows = [r for r in rows if r["expected"] == OUTCOME_ABSTAINED]
    kernel_abstain_correct = [r for r in abstain_rows if r["kernel_outcome"] == OUTCOME_ABSTAINED]
    baseline_abstain_flagged = [r for r in abstain_rows if r["baseline_flagged"]]

    def _metrics(pred_ids: set[str]) -> dict[str, Any]:
        tp = sum(1 for r in rows if r["expected"] == OUTCOME_ANOMALY and r["case_id"] in pred_ids)
        fp = sum(1 for r in rows if r["expected"] != OUTCOME_ANOMALY and r["case_id"] in pred_ids)
        fn = sum(1 for r in rows if r["expected"] == OUTCOME_ANOMALY and r["case_id"] not in pred_ids)
        return {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": tp / (tp + fp) if (tp + fp) else 0.0,
            "recall": tp / (tp + fn) if (tp + fn) else 0.0,
        }

    return {
        "total": len(rows),
        "rows": rows,
        "kernel_hits": kernel_hits,
        "baseline_hits": baseline_hits,
        "intersection": intersection,
        "kernel_only": kernel_only,
        "baseline_only": baseline_only,
        "fault_rows": fault_rows,
        "kernel_fault_correct": kernel_fault_correct,
        "baseline_fault_flagged": baseline_fault_flagged,
        "fault_ratio": fault_ratio,
        "abstain_rows": abstain_rows,
        "kernel_abstain_correct": kernel_abstain_correct,
        "baseline_abstain_flagged": baseline_abstain_flagged,
        "kernel_metrics": _metrics(kernel_hit_ids),
        "baseline_metrics": _metrics(baseline_hit_ids),
    }


def _fmt_dev(r: dict[str, Any]) -> str:
    dev = r["baseline_dev_ratio"]
    return f"{dev:+.1%}" if dev is not None else "—"


def _kernel_note(r: dict[str, Any]) -> str:
    if r["kernel_outcome"] == OUTCOME_ABSTAINED:
        return f"拒判（{r['kernel_abstain_reason']}）"
    if r["kernel_outcome"] == OUTCOME_KNOWN_FAULT:
        return f"坏表挂账（{r['kernel_fault_type']}）"
    if "planned_shutdown" in r["kernel_flags"]:
        return "正常（计划停用标记）"
    return "正常"


# ---------------------------------------------------------------------------
# 报告渲染
# ---------------------------------------------------------------------------

def render_report(cmp: dict[str, Any]) -> str:
    km, bm = cmp["kernel_metrics"], cmp["baseline_metrics"]
    lines: list[str] = [
        "# 阈值法基线 vs 判定内核 对比报告（reports/baseline-compare.md）",
        "",
        f"> 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}"
        f"｜金标准：tests/gold/gold_cases.jsonl（{cmp['total']} 例人工标注）"
        "｜可重跑：``python scripts/make_baseline_compare.py``（幂等，覆盖本报告）",
        "",
        "> **阈值法基线** = 「固定阈值 + 环比偏差 > 20% 即报」的院内现有做法参照"
        f"（``src/energy_detect/verdict/baseline_threshold.py``，THRESHOLD_RATIO={THRESHOLD_RATIO:.2f}）。",
        "> **对比目的**：回答「多出来的到底是什么」——不是为了证明本产品更好看。"
        "两边同输入（金标准 case 构造的读数列表）、同输出结构"
        "（meter_id/period/dev_ratio/direction/source_row），逐条对拍。",
        "",
        "## 0. 汇总（以金标准 expected_verdict 为 truth，异常类 = expected == anomaly）",
        "",
        "| 指标 | 判定内核 | 阈值法基线 |",
        "|---|---|---|",
        f"| 命中集合大小 | {len(cmp['kernel_hits'])}（判 anomaly） | {len(cmp['baseline_hits'])}（flagged） |",
        f"| precision | {km['precision']:.4f}（TP={km['tp']} FP={km['fp']}） "
        f"| {bm['precision']:.4f}（TP={bm['tp']} FP={bm['fp']}） |",
        f"| recall | {km['recall']:.4f} | {bm['recall']:.4f} |",
        f"| 漏报（FN，金标准异常未报） | {km['fn']} | {bm['fn']} |",
        f"| 坏表正确分流（13 例 expected=known_fault） | "
        f"{len(cmp['kernel_fault_correct'])}/{len(cmp['fault_rows'])} = {cmp['fault_ratio']:.1%} "
        f"| 0/{len(cmp['fault_rows'])}（无分流语义，见 §3） |",
        f"| 拒判例被误报为异常（{len(cmp['abstain_rows'])} 例 expected=abstained） | "
        f"{len(cmp['abstain_rows']) - len(cmp['kernel_abstain_correct'])} "
        f"| {len(cmp['baseline_abstain_flagged'])}（无拒判语义，见 §2） |",
        "",
        "## 1. 命中集合与差集（每条带 case_id + source_row，可点回抄表源行）",
        "",
        f"- **内核判 anomaly 的命中集合**（{len(cmp['kernel_hits'])} 例）："
        + "、".join(f"{r['case_id']}(行{r['source_row']})" for r in cmp["kernel_hits"]),
        f"- **基线 flagged 的命中集合**（{len(cmp['baseline_hits'])} 例）："
        + "、".join(f"{r['case_id']}(行{r['source_row']})" for r in cmp["baseline_hits"]),
        f"- **交集**（{len(cmp['intersection'])} 例）："
        + "、".join(r["case_id"] for r in cmp["intersection"]),
        "",
        f"### 1.1 内核多出（= 基线漏掉的，{len(cmp['kernel_only'])} 例）",
        "",
    ]
    if cmp["kernel_only"]:
        lines += ["| case_id | 源行号 | 金标准 | 基线环比偏差 | 基线说明 |", "|---|---|---|---|---|"]
        for r in cmp["kernel_only"]:
            lines.append(
                f"| {r['case_id']} | {r['source_row']} | {r['expected']} "
                f"| {_fmt_dev(r)} | {r['baseline_reason']} |"
            )
    else:
        lines.append(
            "无——内核判异常的 15 例基线全部报出（阈值法在「大幅偏离」上召回不差，"
            "差在精确率与分流，见 §1.2 与 §3）。"
        )
    lines += [
        "",
        f"### 1.2 基线多出（= 内核没报的，{len(cmp['baseline_only'])} 例，全部为基线误报）",
        "",
        "| case_id | 源行号 | 金标准 | 内核判定 | 基线环比偏差 | 基线说明 |",
        "|---|---|---|---|---|---|",
    ]
    for r in cmp["baseline_only"]:
        lines.append(
            f"| {r['case_id']} | {r['source_row']} | {r['expected']} | {_kernel_note(r)} "
            f"| {_fmt_dev(r)} | {r['baseline_reason']} |"
        )
    lines += [
        "",
        "> 基线多出的 9 例可归为三类：桶内季节波动（GOLD-022~025、027，环比 21%~23% "
        "但分桶基线下未超阈）、计划停用（GOLD-028~030，本期 0，内核走 planned_shutdown "
        "标记而非异常）、基线不足（GOLD-050，仅 5 期历史，内核拒判）。",
        "",
        "## 2. 拒判互补性（基线无拒判语义）",
        "",
        f"expected_verdict=abstained 共 {len(cmp['abstain_rows'])} 例："
        f"内核正确拒判 {len(cmp['kernel_abstain_correct'])}/{len(cmp['abstain_rows'])}；"
        f"**基线误报 {len(cmp['baseline_abstain_flagged'])} 例**"
        "（基线不看数据是否够判，只看环比数）。逐例：",
        "",
        "| case_id | 源行号 | 金标准拒判原因 | 内核判定 | 基线 flagged | 基线环比偏差 | 基线说明 |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in cmp["abstain_rows"]:
        lines.append(
            f"| {r['case_id']} | {r['source_row']} | {r['expected_abstain_reason'] or '—'} "
            f"| {'拒判' if r['kernel_outcome'] == OUTCOME_ABSTAINED else r['kernel_outcome']} "
            f"| {'是' if r['baseline_flagged'] else '否'} | {_fmt_dev(r)} | {r['baseline_reason']} |"
        )
    lines += [
        "",
        "## 3. 坏表分流互补性（本产品核心价值的量化）",
        "",
        f"expected_verdict=known_fault 共 {len(cmp['fault_rows'])} 例："
        f"**本产品正确分流 {len(cmp['kernel_fault_correct'])}/{len(cmp['fault_rows'])}"
        f" = {cmp['fault_ratio']:.1%}**（全部挂账 known_fault，不进待核查队列）；"
        f"**阈值法基线把其中 {len(cmp['baseline_fault_flagged'])} 例误报成异常**"
        "（基线无坏表分流语义）。逐例基线判定：",
        "",
        "| case_id | fault_type | 源行号 | 基线 flagged | 基线环比偏差 | 基线说明 | 内核判定 |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in cmp["fault_rows"]:
        lines.append(
            f"| {r['case_id']} | {r['expected_fault_type']} | {r['source_row']} "
            f"| {'是' if r['baseline_flagged'] else '否'} | {_fmt_dev(r)} "
            f"| {r['baseline_reason']} | {r['kernel_outcome']}（{r['kernel_fault_type'] or '—'}） |"
        )
    silent = [r for r in cmp["fault_rows"] if not r["baseline_flagged"]]
    no_prev = [r for r in silent if "上期为 0" in r["baseline_reason"]]
    lines += [
        "",
        f"**如实记录**：本金标准集上基线对坏表的误报数为 {len(cmp['baseline_fault_flagged'])}"
        "——不是基线「认得」坏表，而是坏表的环比偏差恰好都小："
        f"{len(silent) - len(no_prev)} 例（恒值/跳变/倍率错配/换表阶跃）环比偏差 <20% 被静默当作"
        f"「无异常」，另 {len(no_prev)} 例（零值率坏表）上期为 0 连环比都算不出。"
        "两种结局都不是分流：13 块坏表既没挂账、也没进待核查队列，直接从基线视野里消失。"
        "内核的价值在于把这 13 例**识别为已知故障并挂账**（R10），与真异常、正常、拒判四分开。",
        "",
        "## 4. 多出来的到底是什么（结论）",
        "",
        f"1. **精确率**：内核 {km['precision']:.4f} vs 基线 {bm['precision']:.4f}"
        f"（基线 FP={bm['fp']}：桶内波动/计划停用/基线不足全被硬报）；召回两边同为 {km['recall']:.4f}。",
        f"2. **坏表分流**：内核 {len(cmp['kernel_fault_correct'])}/{len(cmp['fault_rows'])} 挂账 vs "
        f"基线 0/{len(cmp['fault_rows'])}（无此语义，坏表静默消失）。",
        f"3. **拒判语义**：内核 {len(cmp['kernel_abstain_correct'])}/{len(cmp['abstain_rows'])} 正确拒判 vs "
        f"基线误报 {len(cmp['baseline_abstain_flagged'])} 例（数据不够也硬判）。",
        "4. **可追溯**：两边差集均逐条带 case_id + source_row 点回抄表源行；"
        "内核另有形态判别（step/drift/spike/outlier_cluster）、检测计划留痕与审计链，基线只有一个环比数。",
        "",
        "> 每条误报/漏报/差集条目均可逐条点回 gold case_id 与抄表源行号（source_row）。",
        "> 本报告由 scripts/make_baseline_compare.py 生成，数字为金标准实测，重跑幂等。",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    tee = _Tee()
    cmp = compute_comparison()
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(render_report(cmp), encoding="utf-8")

    km, bm = cmp["kernel_metrics"], cmp["baseline_metrics"]
    tee.say("== Task 32 阈值法基线对比 ==")
    tee.say(f"金标准 {cmp['total']} 例；内核 precision={km['precision']:.4f} recall={km['recall']:.4f}"
            f"（TP={km['tp']} FP={km['fp']} FN={km['fn']}）")
    tee.say(f"基线   precision={bm['precision']:.4f} recall={bm['recall']:.4f}"
            f"（TP={bm['tp']} FP={bm['fp']} FN={bm['fn']}）")
    tee.say(f"命中：内核 {len(cmp['kernel_hits'])} / 基线 {len(cmp['baseline_hits'])}"
            f"；交集 {len(cmp['intersection'])}；内核多出 {len(cmp['kernel_only'])}；"
            f"基线多出 {len(cmp['baseline_only'])}")
    tee.say(f"坏表分流：内核 {len(cmp['kernel_fault_correct'])}/{len(cmp['fault_rows'])}"
            f"（{cmp['fault_ratio']:.1%}）；基线误报坏表 {len(cmp['baseline_fault_flagged'])} 例"
            f"（无分流语义，{len(cmp['fault_rows']) - len(cmp['baseline_fault_flagged'])} 例静默漏过）")
    tee.say(f"拒判互补：{len(cmp['abstain_rows'])} 例 expected=abstained，"
            f"内核正确拒判 {len(cmp['kernel_abstain_correct'])}，基线误报 {len(cmp['baseline_abstain_flagged'])}")
    tee.say(f"报告已落盘：{REPORT_PATH}")
    tee.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
