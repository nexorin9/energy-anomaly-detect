"""坏表二分（Task 27）。

源产品只有二值标签（``github_ref/pyod/pyod/models/base.py`` 的 ``labels_``
与 ``threshold_``），没有「表坏了」这一层。院内场景里坏表比真异常更常见，
混在一起会把巡检班淹掉。本条把坏表先分流：命中坏表判据的走
「已知异常·挂账」，不进待核查队列（spec.md R10）。

五类判据（按优先级）：

1. ``constant`` 恒值：末段连续 ≥ constant_run 个采样点方差 ≈ 0
   **且非计划停用**（status='stopped' 的区间不判故障，直接标注停用区间）；
2. ``zero_rate`` 零值率超阈：period_value=0 占比 > zero_rate_max；
3. ``jump`` 跳变：cum_value 差分 > step_ratio × period_value × multiplier
   且无对应换表记录（cum 与 period 不自洽突变）；
4. ``multiplier_mismatch`` 倍率错配：cum 差分×multiplier 与 period_value
   呈 ≥2 的整数倍错位（系统性倍率错误）；
5. ``meter_change_step`` 换表阶跃：换表点前后 2 期用量比值突变 > step_ratio
   （R1：表计侧事件挂账，**不判用能异常**）。

本模块只出判定（FaultResult），不写台账、不碰队列——分流接线由
id 11 判定内核负责。阈值经验推断（spec.md 口径纪律），待动力科确认。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..models import MeterChange, MeterReading

#: 坏表类型词表（与 tests/gold/gold_cases.jsonl 的 expected_fault_type 逐字一致）
FAULT_TYPES = ("constant", "zero_rate", "jump", "multiplier_mismatch", "meter_change_step")

# 经验阈值（待动力科确认）
_CONSTANT_VARIANCE_TOL = 1e-9  # 恒值：归一化方差容差
_INTEGER_FACTOR_TOL = 0.05  # 倍率错配：整数倍容差（5%）
_MIN_MISMATCH_FACTOR = 2.0  # 倍率错配：最小错位倍数


@dataclass(frozen=True)
class FaultResult:
    """坏表判定结果。"""

    is_fault: bool
    fault_type: str = ""
    evidence: str = ""  # 命中判据的可读说明（带数值，可复核）
    first_hit_period: str = ""  # 首次命中期

    def __post_init__(self) -> None:
        if self.is_fault and self.fault_type not in FAULT_TYPES:
            raise ValueError(f"is_fault=True 时 fault_type 必须在 {FAULT_TYPES} 内，实为 {self.fault_type!r}")
        if not self.is_fault:
            if self.fault_type:
                raise ValueError("is_fault=False 时 fault_type 必须为空")


def _sorted(readings: list[MeterReading]) -> list[MeterReading]:
    return sorted(readings, key=lambda r: r.read_ts)


def _changes_cover(changes: list[MeterChange] | None, ts) -> bool:
    """换表记录是否覆盖某时间（换表日前后 45 天内视为覆盖该期读数）。"""
    if not changes:
        return False
    from datetime import timedelta

    for c in changes:
        if abs((ts - c.change_date).total_seconds()) <= 45 * 86400:
            return True
    return False


def _check_constant(readings: list[MeterReading], constant_run: int) -> FaultResult | None:
    """恒值判据：末段连续 constant_run 点方差 ≈ 0 且非计划停用。"""
    if len(readings) < constant_run:
        return None
    tail = readings[-constant_run:]
    values = [r.period_value for r in tail]
    mean = sum(values) / len(values)
    if mean == 0:
        return None
    variance = sum((v - mean) ** 2 for v in values) / len(values)
    if variance > _CONSTANT_VARIANCE_TOL * (mean * mean):
        return None
    # 计划停用区分：末段全部 status='stopped' → 不判故障，标注停用区间
    if all(r.status == "stopped" for r in tail):
        return FaultResult(
            is_fault=False,
            evidence=(
                f"末段 {constant_run} 期数值恒定（{values[0]:.4g}）但均为计划停用"
                f"（status=stopped），标注停用区间 {tail[0].period}–{tail[-1].period}，不判故障"
            ),
        )
    return FaultResult(
        is_fault=True,
        fault_type="constant",
        evidence=(
            f"末段连续 {constant_run} 期 period_value 恒为 {values[0]:.6g}"
            f"（归一化方差 {variance / (mean * mean):.2e} ≈ 0）且非计划停用"
        ),
        first_hit_period=tail[0].period,
    )


def _check_zero_rate(readings: list[MeterReading], zero_rate_max: float) -> FaultResult | None:
    """零值率判据：period_value=0 占比 > zero_rate_max。"""
    if not readings:
        return None
    zeros = sum(1 for r in readings if r.period_value == 0)
    rate = zeros / len(readings)
    if rate <= zero_rate_max:
        return None
    first_zero = next(r.period for r in readings if r.period_value == 0)
    return FaultResult(
        is_fault=True,
        fault_type="zero_rate",
        evidence=f"零值率 {rate:.1%} > 阈 {zero_rate_max:.0%}（{zeros}/{len(readings)} 期为 0）",
        first_hit_period=first_zero,
    )


def _check_cum_period_consistency(
    readings: list[MeterReading],
    changes: list[MeterChange] | None,
    step_ratio: float,
) -> FaultResult | None:
    """跳变与倍率错配判据（cum_value 与 period_value 自洽性）。

    自洽关系：``period_value ≈ cum 差分 × multiplier``（本期用量 = 表底差 × 倍率）。

    - **倍率错配**：``factor = period_value / (cum 差分 × multiplier)`` 为 ≥2 的
      整数（5% 容差）——上报用量是表底推导用量的整数倍，倍率设置疑似错位
      （无换表记录解释时挂账）；
    - **跳变**：``cum 差分 > step_ratio × period_value × multiplier``——表底
      突增远超本期用量且非整数倍错位（表计跳变/飞转），无换表记录覆盖时挂账。
    """
    ordered = _sorted(readings)
    for prev, cur in zip(ordered, ordered[1:]):
        cum_diff = cur.cum_value - prev.cum_value
        if cum_diff < 0:
            # 表底回退：本身即不自洽（换表未记录时按跳变处理）
            if not _changes_cover(changes, cur.read_ts):
                return FaultResult(
                    is_fault=True,
                    fault_type="jump",
                    evidence=(
                        f"表底回退 {cum_diff:.6g}（{prev.period}→{cur.period}）"
                        f"且无换表记录，cum 与 period 不自洽"
                    ),
                    first_hit_period=cur.period,
                )
            continue
        diff_scaled = cum_diff * cur.multiplier
        if diff_scaled <= 0 or cur.period_value <= 0:
            continue
        covered = _changes_cover(changes, cur.read_ts)
        # 倍率错配：period_value 是 cum 差分×倍率的整数倍（≥2）错位
        factor = cur.period_value / diff_scaled
        nearest_int = round(factor)
        if (
            not covered
            and nearest_int >= 2
            and abs(factor - nearest_int) <= _INTEGER_FACTOR_TOL * nearest_int
        ):
            return FaultResult(
                is_fault=True,
                fault_type="multiplier_mismatch",
                evidence=(
                    f"{cur.period}：period_value / (cum 差分×倍率) = {factor:.3f}"
                    f" ≈ 整数 {nearest_int} 倍错位（记录倍率 {cur.multiplier:g} 疑似错配，"
                    f"无换表记录解释）"
                ),
                first_hit_period=cur.period,
            )
        # 跳变：cum 差分远超本期用量×倍率且无换表记录覆盖
        if not covered and cum_diff > step_ratio * cur.period_value * cur.multiplier:
            return FaultResult(
                is_fault=True,
                fault_type="jump",
                evidence=(
                    f"{cur.period}：cum 差分 {cum_diff:.6g} > {step_ratio:g}×本期用量×倍率"
                    f"（{cur.period_value * cur.multiplier:.6g}）且无换表记录"
                ),
                first_hit_period=cur.period,
            )
    return None


def _check_meter_change_step(
    readings: list[MeterReading],
    changes: list[MeterChange] | None,
    step_ratio: float,
) -> FaultResult | None:
    """换表阶跃判据（R1）：换表点前后 2 期用量比值突变超阈 → 表计侧事件挂账。"""
    if not changes:
        return None
    ordered = _sorted(readings)
    for c in changes:
        before = [r for r in ordered if r.read_ts < c.change_date]
        after = [r for r in ordered if r.read_ts >= c.change_date]
        if not before or not after:
            continue
        b_mean = sum(r.period_value for r in before[-2:]) / len(before[-2:])
        a_mean = sum(r.period_value for r in after[:2]) / len(after[:2])
        if b_mean <= 0 or a_mean <= 0:
            continue
        ratio = max(a_mean / b_mean, b_mean / a_mean)
        if ratio > step_ratio:
            return FaultResult(
                is_fault=True,
                fault_type="meter_change_step",
                evidence=(
                    f"换表 {c.change_date.date()}（{c.old_meter_no}→{c.new_meter_no}）"
                    f"前后 2 期用量比值 {ratio:.2f} > 阈 {step_ratio:g}，"
                    f"判换表事件挂账，不判用能异常（R1）"
                ),
                first_hit_period=after[0].period,
            )
    return None


def detect_faults(
    readings: list[MeterReading],
    changes: list[MeterChange] | None = None,
    constant_run: int = 3,
    zero_rate_max: float = 0.5,
    step_ratio: float = 2.0,
) -> FaultResult:
    """对一块表计的读数序列做坏表二分。

    按优先级 constant → zero_rate → jump/multiplier_mismatch →
    meter_change_step 检查，命中即返回；全部未命中返回
    ``FaultResult(is_fault=False)``（正常走判定内核的异常/拒判分流）。
    """
    if not readings:
        raise ValueError("坏表判据输入为空：表计没有任何读数")

    result = _check_constant(readings, constant_run)
    if result is not None and result.is_fault:
        return result
    # 计划停用标注（is_fault=False 但 evidence 非空）直接透传，不再查后续
    if result is not None and not result.is_fault and result.evidence:
        return result

    result = _check_zero_rate(readings, zero_rate_max)
    if result is not None:
        return result

    result = _check_cum_period_consistency(readings, changes, step_ratio)
    if result is not None:
        return result

    result = _check_meter_change_step(readings, changes, step_ratio)
    if result is not None:
        return result

    return FaultResult(is_fault=False)


__all__ = ["FAULT_TYPES", "FaultResult", "detect_faults"]