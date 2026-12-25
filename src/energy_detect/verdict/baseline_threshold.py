"""阈值法基线（Task 32）：院内现有做法的参照实现。

院内现有做法基本是「固定阈值 + 环比偏差」：本期用量相对上期环比偏差
超过 20% 即报异常。本模块把该做法原样实现为一个与判定内核**同输入
同输出结构**的基线，供 ``scripts/make_baseline_compare.py`` 在
``tests/gold/`` 63 例金标准上逐条对比。

**与本产品判定内核（verdict/kernel.py）的差别（刻意为之，不补齐）**：

- 无坏表分流：恒值/零值/跳变/倍率错配/换表阶跃一律不识别，
  坏表要么被静默放过（环比偏差小），要么连环比都算不出（上期为 0）；
- 无拒判语义：基线不足/缺失率超阈/口径不明/实体未绑定照判不误，
  数据不够时也会硬报（见金标准 GOLD-050）；
- 无形态判别：不区分阶跃/漂移/尖峰/离群团，只给一个环比数；
- 基线口径固定为「上一期读数」：不做工作日/周末/节假日分桶，
  季节性桶内波动（如 GOLD-022~025 夏季抬升 21%~23%）会误报。

这些差别不是缺陷清单，而是对比报告要量化的对象——回答
「相对院内现有做法，多出来的到底是什么」。
"""

from __future__ import annotations

from dataclasses import dataclass

from ..models import MeterReading

#: 环比偏差阈值（院内现有做法：固定阈值 + 环比偏差 > 20% 即报）
THRESHOLD_RATIO = 0.20


@dataclass(frozen=True)
class ThresholdBaselineResult:
    """阈值法基线在一块表计一期上的判定结果（与内核出参同结构可比对）。"""

    meter_id: str
    period: str
    flagged: bool
    """是否报异常（环比偏差 |dev| > THRESHOLD_RATIO）。"""

    dev_ratio: float | None
    """环比偏离（本期 period_value vs 上期 period_value）；无上期/上期为 0 时为 None。"""

    direction: str
    """'high' / 'low' / ''（dev_ratio 为 None 或 0 时为空）。"""

    source_row: int
    """本期读数的抄表源行号，可点回源表核对。"""

    reason: str
    """判定说明（含不硬判的情形：无上期 / 上期为 0）。"""


def threshold_baseline(readings: list[MeterReading]) -> ThresholdBaselineResult:
    """阈值法基线：本期 period_value 相对上期环比偏差 |dev| > 20% 即报异常。

    - 与本产品**同输入同输出结构**：入参 ``list[MeterReading]``
      （历史 + 本期，按 read_ts 升序；内部仍排序兜底），
      出参带 meter_id/period/dev_ratio/direction/source_row 的可比对结构；
    - 无上期读数 → ``flagged=False``，reason='无上期，基线不可比'（不硬判）；
    - 上期为 0 → ``flagged=False``，reason='上期为 0 无法算环比'；
    - **无坏表分流、无拒判语义、无形态判别**——这正是它与本产品的差别，
      对比报告（reports/baseline-compare.md）要量化这个差别。
    """
    ordered = sorted(readings, key=lambda r: r.read_ts)
    if not ordered:
        return ThresholdBaselineResult(
            meter_id="", period="", flagged=False, dev_ratio=None,
            direction="", source_row=0, reason="无读数，基线不可比",
        )

    current = ordered[-1]
    if len(ordered) < 2:
        # 无上期：不硬判（基线不可比），但保留可点回行号
        return ThresholdBaselineResult(
            meter_id=current.meter_id, period=current.period, flagged=False,
            dev_ratio=None, direction="", source_row=current.source_row,
            reason="无上期，基线不可比",
        )

    previous = ordered[-2]
    if previous.period_value == 0:
        return ThresholdBaselineResult(
            meter_id=current.meter_id, period=current.period, flagged=False,
            dev_ratio=None, direction="", source_row=current.source_row,
            reason="上期为 0 无法算环比",
        )

    dev_ratio = (current.period_value - previous.period_value) / previous.period_value
    direction = "high" if dev_ratio > 0 else ("low" if dev_ratio < 0 else "")
    flagged = abs(dev_ratio) > THRESHOLD_RATIO
    if flagged:
        reason = (
            f"环比偏差 {dev_ratio:+.1%} 超过阈值 {THRESHOLD_RATIO:.0%}，报异常"
        )
    else:
        reason = (
            f"环比偏差 {dev_ratio:+.1%} 未超阈值 {THRESHOLD_RATIO:.0%}，不报"
        )
    return ThresholdBaselineResult(
        meter_id=current.meter_id, period=current.period, flagged=flagged,
        dev_ratio=dev_ratio, direction=direction,
        source_row=current.source_row, reason=reason,
    )


__all__ = ["THRESHOLD_RATIO", "ThresholdBaselineResult", "threshold_baseline"]
