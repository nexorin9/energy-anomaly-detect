"""跑批编排：读数 → 分组 → 基线 → 判定 → 落盘。

Task 1 落的是整条主路径的最窄一段：
``抄表文件投递 → 归一化 MeterReading → 按表计分组算本期 vs 往期均值偏离
→ 产出带证据行的判定 → 写 out/verdicts.csv``。

后续任务在同一编排上加段：多检测器共识（id 31）、坏表二分（id 27）、
拒判语义（id 28）、归因翻译（id 30）、核查单生成（id 35）。编排入口
（``run_batch``）与落盘格式保持不变，只是判定来源更细。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .engine.baseline import (
    DEFAULT_DEVIATION_THRESHOLD,
    MIN_HISTORY_PERIODS,
    BaselineResult,
    compute_baseline,
    to_verdict,
)
from .ingest.file_adapter import group_by_meter, read_meter_readings
from .models import MeterReading, Verdict

#: 竖切段使用的检测器名；后续任务换为受限候选集选型产出的计划。
NARROW_DETECTOR_NAME = "period-mean-deviation"

#: 判定状态
STATE_CANDIDATE = "异常候选"
STATE_NORMAL = "正常"
STATE_ABSTAIN = "不可判定"

#: 落盘列顺序
VERDICT_COLUMNS = [
    "meter_id",
    "building_code",
    "dept_code",
    "energy_type",
    "unit",
    "period",
    "read_ts",
    "current_value",
    "baseline_mean",
    "baseline_periods",
    "dev_ratio",
    "dev_pct",
    "direction",
    "state",
    "detector_name",
    "threshold",
    "source_row",
    "evidence_rows",
    "flags",
]


@dataclass(frozen=True)
class MeterAssessment:
    """一块表计在最新期间上的评估结果（含正常与不可判定）。"""

    meter_id: str
    state: str
    baseline: BaselineResult
    verdict: Verdict | None = None
    abstain_reason: str = ""


@dataclass(frozen=True)
class BatchResult:
    """一批跑批的结果摘要。"""

    source: str
    encoding: str
    readings: tuple[MeterReading, ...]
    rejected_rows: tuple
    assessments: tuple[MeterAssessment, ...]
    output_path: str
    written_rows: int

    @property
    def candidates(self) -> tuple[MeterAssessment, ...]:
        return tuple(a for a in self.assessments if a.state == STATE_CANDIDATE)

    @property
    def abstained(self) -> tuple[MeterAssessment, ...]:
        return tuple(a for a in self.assessments if a.state == STATE_ABSTAIN)


def assess_meter(
    readings: Sequence[MeterReading],
    threshold: float = DEFAULT_DEVIATION_THRESHOLD,
    min_history: int = MIN_HISTORY_PERIODS,
) -> MeterAssessment:
    """评估一块表计的最新一期相对往期均值的偏离。

    往期期数不足或往期均值为 0 时不硬判，标「不可判定」——把口径不明的
    数据硬判成异常，正是这类工具最常见的翻车方式。
    """
    if not readings:
        raise ValueError("表计没有任何读数")
    ordered = sorted(readings, key=lambda r: r.read_ts)
    current = ordered[-1]
    history = ordered[:-1]
    baseline = compute_baseline(history, current, threshold=threshold, min_history=min_history)
    if not baseline.enough_history:
        return MeterAssessment(
            meter_id=current.meter_id,
            state=STATE_ABSTAIN,
            baseline=baseline,
            abstain_reason=baseline.reason,
        )
    if abs(baseline.dev_ratio) < threshold:
        return MeterAssessment(meter_id=current.meter_id, state=STATE_NORMAL, baseline=baseline)
    return MeterAssessment(
        meter_id=current.meter_id,
        state=STATE_CANDIDATE,
        baseline=baseline,
        verdict=to_verdict(baseline, NARROW_DETECTOR_NAME),
    )


def _verdict_row(assessment: MeterAssessment, threshold: float) -> dict:
    """把评估结果摊平成落盘行。"""
    baseline = assessment.baseline
    verdict = assessment.verdict
    return {
        "meter_id": baseline.meter_id,
        "building_code": baseline.current.building_code,
        "dept_code": baseline.current.dept_code,
        "energy_type": baseline.current.energy_type,
        "unit": baseline.current.unit,
        "period": baseline.period,
        "read_ts": baseline.current.read_ts.isoformat(),
        "current_value": f"{baseline.current.period_value:.2f}",
        "baseline_mean": f"{baseline.baseline_mean:.2f}",
        "baseline_periods": "|".join(baseline.baseline_periods),
        "dev_ratio": f"{baseline.dev_ratio:.4f}",
        "dev_pct": f"{baseline.dev_pct:.2f}",
        "direction": baseline.direction,
        "state": assessment.state,
        "detector_name": NARROW_DETECTOR_NAME,
        "threshold": f"{threshold:.2f}",
        "source_row": baseline.current.source_row,
        "evidence_rows": len(verdict.evidence_rows) if verdict else 0,
        "flags": "|".join(baseline.current.flags),
    }


def write_verdicts_csv(
    assessments: Sequence[MeterAssessment],
    out_path: str | Path,
    threshold: float = DEFAULT_DEVIATION_THRESHOLD,
) -> int:
    """把评估结果写成 csv，返回落盘行数。"""
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=VERDICT_COLUMNS)
        writer.writeheader()
        count = 0
        for assessment in assessments:
            writer.writerow(_verdict_row(assessment, threshold))
            count += 1
    return count


def run_batch(
    source: str | Path,
    out_path: str | Path,
    threshold: float = DEFAULT_DEVIATION_THRESHOLD,
    min_history: int = MIN_HISTORY_PERIODS,
) -> BatchResult:
    """跑一批：从抄表文件读数，算偏离，落盘判定清单。"""
    result = read_meter_readings(source)
    grouped = group_by_meter(result.readings)
    assessments = tuple(
        assess_meter(items, threshold=threshold, min_history=min_history)
        for _meter_id, items in sorted(grouped.items())
    )
    written = write_verdicts_csv(assessments, out_path, threshold=threshold)
    return BatchResult(
        source=str(source),
        encoding=result.encoding,
        readings=result.readings,
        rejected_rows=result.rejected_rows,
        assessments=assessments,
        output_path=str(out_path),
        written_rows=written,
    )
