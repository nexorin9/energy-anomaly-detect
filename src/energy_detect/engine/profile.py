"""表计画像扩展（Task 22）。

源产品有 ``profile_data``（``github_ref/pyod/pyod/utils/ad_engine.py:76``：
模态、样本数、特征数、缺失、维度分级），但它的 ``_sniff_data_type``
永远返回不了 ``time_series``（已知缺陷）。本轮**显式指定**
``data_type='time_series'`` 并在画像结果里记 ``profile_source='explicit'``，
另补院内维度：

- 采样粒度（日 / 月）：由相邻读数时间间隔中位数推断；
- 缺失率：**按采样点**统计（期望期数网格上缺多少个采样点），非按行；
  缺失率 > 30% 标 ``insufficient``，让后续跳过本表（spec.md R9）；
- 季节性强度：按周内同相位（同 weekday）样本分档 weak / moderate / strong；
  weak 时选型不得选需要强季节性的检测器（id 8 落地约束）；
- 可用历史长度：去重期间数（不含最新一期）；
- 量纲与单位：energy_type + unit。

画像结果直接喂给 id 8 的受限候选集选型与 id 29 的形态分类。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime

from ..models import MeterReading

#: 缺失率上限：超过即标 insufficient（spec.md R9，经验推断待动力科确认）
DEFAULT_MISSING_RATE_MAX = 0.30

#: 粒度判定阈值：相邻读数间隔中位数 ≤ 该天数 → daily，否则 monthly。
#: 月度抄表间隔约 28–31 天，日粒度间隔约 1 天，7 天可稳妥分开。
_GRANULARITY_DAILY_MAX_DAYS = 7

#: 季节性分档阈值（周内同相位均值的变异系数 CV；经验推断待动力科确认）
_SEASONALITY_WEAK_MAX = 0.15
_SEASONALITY_MODERATE_MAX = 0.40


@dataclass(frozen=True)
class MeterProfile:
    """一块表计的画像（院内扩展字段齐备）。"""

    meter_id: str
    data_type: str = "time_series"  # 显式指定，绕过源 _sniff_data_type 缺陷
    profile_source: str = "explicit"
    n_samples: int = 0  # 采样点数（现有读数行）
    n_features: int = 1  # 单表计单变量序列
    missing_rate: float = 0.0  # 按采样点统计（网格缺失占比）
    insufficient: bool = False  # missing_rate > 上限 → True（R9 跳过本表）
    granularity: str = "monthly"  # daily | monthly
    seasonality: str = "weak"  # weak | moderate | strong
    available_history_periods: int = 0  # 去重期间数 − 1（不含最新一期）
    energy_type: str = ""
    unit: str = ""
    values: tuple[float, ...] = ()
    read_ts: tuple[datetime, ...] = ()
    source_rows: tuple[int, ...] = ()

    def to_dict(self) -> dict:
        """导出为选型/审计使用的扁平字典（不落业务明细全文）。"""
        return {
            "meter_id": self.meter_id,
            "data_type": self.data_type,
            "profile_source": self.profile_source,
            "n_samples": self.n_samples,
            "n_features": self.n_features,
            "missing_rate": round(self.missing_rate, 4),
            "insufficient": self.insufficient,
            "granularity": self.granularity,
            "seasonality": self.seasonality,
            "available_history_periods": self.available_history_periods,
            "energy_type": self.energy_type,
            "unit": self.unit,
        }


def _infer_granularity(read_ts: list[datetime]) -> str:
    """由相邻读数间隔中位数推断采样粒度。"""
    if len(read_ts) < 2:
        return "monthly"
    gaps = [
        (b - a).total_seconds() / 86400.0
        for a, b in zip(sorted(read_ts), sorted(read_ts)[1:])
        if (b - a).total_seconds() > 0
    ]
    if not gaps:
        return "monthly"
    median_gap = statistics.median(gaps)
    return "daily" if median_gap <= _GRANULARITY_DAILY_MAX_DAYS else "monthly"


def _seasonality_strength(readings: list[MeterReading]) -> str:
    """周内同相位（同 weekday）样本的变异系数分档。

    口径：按 weekday 分组（组内 ≥2 个样本才计入），取各组均值的
    变异系数 CV = std(means)/mean(means)；CV 越大说明周内相位差异越
    显著（季节性越强）。无可用组 → weak（月度抄表相位分辨率有限，
    多数落在 weak/moderate，属预期）。
    """
    groups: dict[int, list[float]] = {}
    for r in readings:
        groups.setdefault(r.read_ts.weekday(), []).append(r.period_value)
    phase_means = [
        statistics.mean(vals) for vals in groups.values() if len(vals) >= 2
    ]
    if len(phase_means) < 2:
        return "weak"
    mean_of_means = statistics.mean(phase_means)
    if mean_of_means <= 0:
        return "weak"
    cv = statistics.pstdev(phase_means) / mean_of_means
    if cv < _SEASONALITY_WEAK_MAX:
        return "weak"
    if cv <= _SEASONALITY_MODERATE_MAX:
        return "moderate"
    return "strong"


def profile_meter(
    readings: list[MeterReading],
    missing_rate_max: float = DEFAULT_MISSING_RATE_MAX,
    grid_periods: int | None = None,
) -> MeterProfile:
    """对一块表计的有序读数序列做画像。

    ``readings`` 为该表计全部读数（历史 + 本期），按 ``read_ts`` 升序。
    ``grid_periods`` 为期望采样期数网格（缺省按首末期间跨度推断）；
    缺失率 = (网格期数 − 现有读数覆盖的期数) / 网格期数，**按采样点**
    而非按行统计。
    """
    if not readings:
        raise ValueError("画像输入为空：表计没有任何读数")
    ordered = sorted(readings, key=lambda r: r.read_ts)
    periods = {r.period for r in ordered}

    if grid_periods is None:
        # 期望网格 = 首末月份跨度 + 1（含端点），至少覆盖现有期数
        first, last = ordered[0].read_ts, ordered[-1].read_ts
        span = (last.year - first.year) * 12 + (last.month - first.month) + 1
        grid_periods = max(span, len(periods))
    grid_periods = max(grid_periods, len(periods))

    missing_rate = max(0.0, (grid_periods - len(periods)) / grid_periods)

    return MeterProfile(
        meter_id=ordered[0].meter_id,
        data_type="time_series",
        profile_source="explicit",
        n_samples=len(ordered),
        n_features=1,
        missing_rate=missing_rate,
        insufficient=missing_rate > missing_rate_max,
        granularity=_infer_granularity([r.read_ts for r in ordered]),
        seasonality=_seasonality_strength(ordered),
        available_history_periods=max(0, len(periods) - 1),
        energy_type=ordered[-1].energy_type,
        unit=ordered[-1].unit,
        values=tuple(r.period_value for r in ordered),
        read_ts=tuple(r.read_ts for r in ordered),
        source_rows=tuple(r.source_row for r in ordered),
    )


__all__ = [
    "DEFAULT_MISSING_RATE_MAX",
    "MeterProfile",
    "profile_meter",
]