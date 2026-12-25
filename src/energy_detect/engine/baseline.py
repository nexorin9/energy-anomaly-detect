"""基线与最窄偏离检测（竖切段）。

源产品在这一段的做法是「对整张特征矩阵跑一个检测器，把分数映射回行号」
（``pyod/utils/ad_engine.py:677 run_detection`` → ``:742 analyze_results``
→ ``:809 explain_findings``）。院内语义不同：本产品要回答的是
**「这块表计本期比它自己以往用得多还是少」**，因此基线必须是**这块表计
自身的历史**，而不是全体样本的分布。

Task 1 只落最窄一段：按 ``meter_id`` 分组，取本期读数与往期读数均值比较，
产出偏离倍数与方向，并附带可点回抄表源行号的证据行。后续任务把这条基线
加深为按作息分桶的基线（id 21）、换表点分段（id 7）、滑窗映射（id 23）。

Task 7 / Task 21 已落地：``compute_baseline`` 增加可选 ``segment`` 参数
（换表段内才取往期，跨段不比对）；文末追加作息分桶基线
（``classify_day`` / ``classify_bucket`` / ``BucketBaseline`` /
``compute_bucket_baseline``）。既有竖切函数行为不变（batch.py 与
test_vertical_slice.py 依赖）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date as _date, datetime

from ..models import BuildingSchedule, EvidenceRow, MeterReading, Verdict

from .binding import ABSTAIN_BASELINE_INSUFFICIENT, normalize_code

#: 偏离倍数阈值：本期用量高于/低于往期均值超过该比例即列为待核查候选。
#: 院内口径待动力科确认（经验推断，见 spec.md 待确认清单）。
DEFAULT_DEVIATION_THRESHOLD = 0.30

#: 往期最少期数：少于该期数则基线不足，不出判定（经验推断）。
MIN_HISTORY_PERIODS = 2


@dataclass(frozen=True)
class BaselineResult:
    """一块表计在某一期上的基线与偏离量。"""

    meter_id: str
    period: str
    current: MeterReading
    baseline_mean: float
    baseline_periods: tuple[str, ...]
    dev_ratio: float
    direction: str
    history: tuple[MeterReading, ...]
    enough_history: bool
    reason: str = ""

    @property
    def dev_pct(self) -> float:
        return self.dev_ratio * 100.0


def compute_baseline(
    history: list[MeterReading],
    current: MeterReading,
    threshold: float = DEFAULT_DEVIATION_THRESHOLD,
    min_history: int = MIN_HISTORY_PERIODS,
    segment: list[MeterReading] | None = None,
) -> BaselineResult:
    """算本期相对往期均值的偏离。

    ``history`` 为该表计本期之前的读数（按时间升序）。

    ``segment``（Task 7，可选）：本期所属的换表段。给了 segment 就只在段内
    取往期作基线（**跨段不比对**——否则一次换表就把阶跃变成误报）；缺省
    ``None`` 时行为与旧版完全一致。段匹配按读数相等进行（``MeterReading``
    为 frozen dataclass，可哈希入集合）；空 segment 视为段内无往期。
    """
    if segment is not None:
        segment_set = set(segment)
        history = [r for r in history if r in segment_set]
    usable = [r for r in history if r.period != current.period]
    periods = tuple(r.period for r in usable)
    if len(usable) < min_history:
        return BaselineResult(
            meter_id=current.meter_id,
            period=current.period,
            current=current,
            baseline_mean=0.0,
            baseline_periods=periods,
            dev_ratio=0.0,
            direction="unknown",
            history=tuple(usable),
            enough_history=False,
            reason=f"可用历史仅 {len(usable)} 期，少于最少 {min_history} 期，基线不足",
        )

    baseline_mean = sum(r.period_value for r in usable) / len(usable)
    if baseline_mean <= 0:
        return BaselineResult(
            meter_id=current.meter_id,
            period=current.period,
            current=current,
            baseline_mean=baseline_mean,
            baseline_periods=periods,
            dev_ratio=0.0,
            direction="unknown",
            history=tuple(usable),
            enough_history=False,
            reason="往期均值为 0，无法计算偏离倍数",
        )

    dev_ratio = (current.period_value - baseline_mean) / baseline_mean
    direction = "high" if dev_ratio > 0 else "low"
    return BaselineResult(
        meter_id=current.meter_id,
        period=current.period,
        current=current,
        baseline_mean=baseline_mean,
        baseline_periods=periods,
        dev_ratio=dev_ratio,
        direction=direction,
        history=tuple(usable),
        enough_history=True,
        reason="",
    )


def _z_score(value: float, samples: list[float]) -> float | None:
    """在窗口内自身历史上算 z 分；样本不足或方差为 0 时留空。"""
    if len(samples) < 2:
        return None
    mean = sum(samples) / len(samples)
    variance = sum((s - mean) ** 2 for s in samples) / (len(samples) - 1)
    if variance <= 0:
        return None
    return (value - mean) / (variance ** 0.5)


def build_evidence_rows(
    baseline: BaselineResult,
) -> tuple[EvidenceRow, ...]:
    """构造证据行：本期实测 + 往期各期实测，每行带可点回的源行号。"""
    samples = [r.period_value for r in baseline.history]
    rows: list[EvidenceRow] = []
    for reading in baseline.history:
        rows.append(
            EvidenceRow(
                ts=reading.read_ts,
                value=reading.period_value,
                baseline=baseline.baseline_mean,
                z=_z_score(reading.period_value, samples),
                source_row=reading.source_row,
            )
        )
    rows.append(
        EvidenceRow(
            ts=baseline.current.read_ts,
            value=baseline.current.period_value,
            baseline=baseline.baseline_mean,
            z=_z_score(baseline.current.period_value, samples),
            source_row=baseline.current.source_row,
        )
    )
    return tuple(rows)


def to_verdict(baseline: BaselineResult, detector_name: str) -> Verdict:
    """把基线结果转成一条判定。"""
    return Verdict(
        meter_id=baseline.meter_id,
        building_code=baseline.current.building_code,
        dept_code=baseline.current.dept_code,
        energy_type=baseline.current.energy_type,
        unit=baseline.current.unit,
        period=baseline.period,
        read_ts=baseline.current.read_ts,
        current_value=baseline.current.period_value,
        baseline_mean=baseline.baseline_mean,
        baseline_periods=baseline.baseline_periods,
        dev_ratio=baseline.dev_ratio,
        dev_pct=baseline.dev_pct,
        direction=baseline.direction,
        threshold=DEFAULT_DEVIATION_THRESHOLD,
        detector_name=detector_name,
        source_row=baseline.current.source_row,
        evidence_rows=build_evidence_rows(baseline),
        flags=baseline.current.flags,
    )


# --------------------------------------------------------------------------
# 季节性 · 作息分桶基线（Task 21，spec.md R5 / R7）
# --------------------------------------------------------------------------

#: id 21：有效历史最少期数（spec.md R7：≥ 6 期可用历史方可建模）。
DEFAULT_MIN_PERIODS = 6

#: id 21：桶内最少样本期数（桶内样本 < 3 期视为该桶不可用）。
DEFAULT_MIN_BUCKET_SAMPLES = 3

#: daypart 词表：``all``（该 day_type 无作息行）/ ``day`` / ``night``。
DAYPART_ALL = "all"
DAYPART_DAY = "day"
DAYPART_NIGHT = "night"


def _norm_holiday_keys(holiday_dates) -> frozenset[str]:
    """节假日表统一为 ``YYYY-MM-DD`` 字符串（兼容 date / datetime 入参）。"""
    keys: set[str] = set()
    for item in holiday_dates or ():
        if isinstance(item, datetime):
            keys.add(item.date().isoformat())
        elif isinstance(item, _date):
            keys.add(item.isoformat())
        else:
            keys.add(str(item).strip())
    return frozenset(keys)


def classify_day(date, holiday_dates: frozenset[str] = frozenset()) -> str:
    """日期归为 ``workday / weekend / holiday`` 三类之一。

    - 日期在 ``holiday_dates`` 中 → ``holiday``（先判，优先于周末）；
    - 周六 / 周日 → ``weekend``；
    - 其余 → ``workday``。

    ``holiday_dates`` 由调用方传入（台账 / 日历，``YYYY-MM-DD`` 字符串）；
    本函数**不内置节假日表**（各院放假安排不同）。``date`` 接受
    ``date`` / ``datetime`` / ISO 字符串。
    """
    if isinstance(date, str):
        date = _date.fromisoformat(date.strip())
    if isinstance(date, datetime):
        date = date.date()
    if not isinstance(date, _date):
        raise TypeError(
            f"classify_day 需要 date/datetime/ISO 字符串，实为 {type(date).__name__}"
        )
    if date.isoformat() in _norm_holiday_keys(holiday_dates):
        return "holiday"
    if date.weekday() >= 5:
        return "weekend"
    return "workday"


def _parse_hhmm(value: str) -> int:
    """``HH:MM`` → 当日零时起分钟数。"""
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def _is_night_window(schedule: BuildingSchedule) -> bool:
    """作息窗口是否为「夜间窗」。

    判据（满足其一）：窗口跨零点（``window_start > window_end``，如
    19:00–07:00）；或 ``label`` 含「夜」。日间窗（如 08:00–18:00
    label=日间）**不是**夜间窗——否则工作日 10:00 的读数会落进
    ``workday_night`` 桶，分桶即失去意义（task 21 的 bucket 语义按夜间窗判）。
    """
    if _parse_hhmm(schedule.window_start) > _parse_hhmm(schedule.window_end):
        return True
    return "夜" in (schedule.label or "")


def _in_window(minutes: int, start: int, end: int) -> bool:
    """零时起分钟数是否落在 ``[start, end)``。

    跨零点窗口（``start > end``）正确切成两段判定：当日 ``[start, 24:00)``
    + 次日 ``[00:00, end)``，两段都归属读数自身的 day_type（task 21
    step 2）。零长窗口（``start == end``）不覆盖任何时刻。
    """
    if start == end:
        return False
    if start < end:
        return start <= minutes < end
    return minutes >= start or minutes < end


def _daypart(read_ts: datetime, rows: list[BuildingSchedule]) -> str:
    """按楼栋作息行定时段：无行 → ``all``；落在夜间窗内 → ``night``；否则 ``day``。"""
    if not rows:
        return DAYPART_ALL
    minutes = read_ts.hour * 60 + read_ts.minute
    for schedule in rows:
        if not _is_night_window(schedule):
            continue
        if _in_window(
            minutes,
            _parse_hhmm(schedule.window_start),
            _parse_hhmm(schedule.window_end),
        ):
            return DAYPART_NIGHT
    return DAYPART_DAY


def classify_bucket(
    read_ts: datetime,
    building_code: str,
    schedules: list[BuildingSchedule],
    holiday_dates: frozenset[str] = frozenset(),
) -> str:
    """一条读数的桶名：``f'{day_type}_{daypart}'``（如 ``workday_night`` /
    ``weekend_all``）。

    day_type 由 :func:`classify_day` 判定；daypart 由该楼栋（按归一码匹配）
    该 day_type 的作息行判定：无作息行 → ``all``（weekend / holiday 统一
    如此）；read_ts 落在夜间窗内 → ``night``，否则 → ``day``。
    """
    day_type = classify_day(read_ts, holiday_dates)
    key = normalize_code(building_code)
    rows = [
        s
        for s in schedules
        if normalize_code(s.building_code) == key and s.day_type == day_type
    ]
    return f"{day_type}_{_daypart(read_ts, rows)}"


@dataclass(frozen=True)
class BucketBaseline:
    """本期期望值与波动幅度（按 (day_type, daypart) 分桶，task 21）。

    ``usable=False`` 时 ``expected=None``、不产出偏离倍数（R7 纪律：拒判
    优于硬判）；``basis`` 在不可用时无业务含义，固定 ``'primary'``。
    ``reason`` 内嵌金标准词表（如 ``baseline_insufficient``）与「基线不足」
    字样，供判定层（verdict/abstain.py）映射拒判枚举；回退时写明回退。
    """

    meter_id: str
    period: str
    bucket: str
    expected: float | None
    spread: float
    n_samples: int
    usable: bool
    basis: str  # 'primary' | 'fallback'
    reason: str = ""


def _mean_spread(values: list[float]) -> tuple[float, float]:
    """桶内均值与样本标准差；样本 < 2 时标准差取 0.0。"""
    n = len(values)
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0
    variance = sum((v - mean) ** 2 for v in values) / (n - 1)
    return mean, variance**0.5


def compute_bucket_baseline(
    history: list[MeterReading],
    current: MeterReading,
    schedules: list[BuildingSchedule],
    holiday_dates: frozenset[str] = frozenset(),
    min_periods: int = DEFAULT_MIN_PERIODS,
    min_bucket_samples: int = DEFAULT_MIN_BUCKET_SAMPLES,
) -> BucketBaseline:
    """季节性 · 作息分桶基线（spec.md R5 / R7，task 21）。

    流程：

    1. ``history`` 只取与 ``current`` 同表计编号（归一码）的读数，剔除与
       ``current`` 同期间的行；去重期数 < ``min_periods``（默认 6，R7）→
       ``usable=False``、``expected=None``，**不产出偏离倍数**；
    2. 每个样本按 :func:`classify_bucket` 归桶（``workday_night`` /
       ``weekend_all`` 等），找与本期同桶的历史样本；桶内样本 <
       ``min_bucket_samples``（默认 3）→ 该桶不可用；
    3. **节假日回退**：``holiday`` 桶不足时回退到同 daypart（或 ``all``）的
       ``workday`` 桶并标 ``basis='fallback'``，reason 写明回退；工作日回退
       桶也不足 → ``usable=False``。其他 day_type 不回退（holiday 桶不与
       workday 桶混用，weekend 亦不混）；
    4. ``expected`` = 桶内 ``period_value`` 均值；``spread`` = 桶内样本标准差
       （样本 < 2 时 0.0）。

    ``history`` 应为**同一换表段内**的读数（跨段不比对，见
    ``binding.segment_by_changes`` 与 ``compute_baseline(segment=...)``）；
    本函数不猜分段归属。
    """
    cur_meter = normalize_code(current.meter_id)
    same_meter = [r for r in history if normalize_code(r.meter_id) == cur_meter]
    usable_history = [r for r in same_meter if r.period != current.period]
    valid_periods = {r.period for r in usable_history}

    current_bucket = classify_bucket(
        current.read_ts, current.building_code, schedules, holiday_dates
    )

    # 1) R7：有效历史期数不足 → 拒判，不产出偏离倍数
    if len(valid_periods) < min_periods:
        return BucketBaseline(
            meter_id=current.meter_id,
            period=current.period,
            bucket=current_bucket,
            expected=None,
            spread=0.0,
            n_samples=0,
            usable=False,
            basis="primary",
            reason=(
                f"基线不足（{ABSTAIN_BASELINE_INSUFFICIENT}）：有效历史 "
                f"{len(valid_periods)} 期 < {min_periods} 期（R7），"
                f"不产出偏离倍数"
            ),
        )

    def bucket_samples(bucket: str) -> list[MeterReading]:
        return [
            r
            for r in usable_history
            if classify_bucket(
                r.read_ts, r.building_code, schedules, holiday_dates
            )
            == bucket
        ]

    # 2) 同桶样本充足 → 主基线
    samples = bucket_samples(current_bucket)
    if len(samples) >= min_bucket_samples:
        expected, spread = _mean_spread([r.period_value for r in samples])
        return BucketBaseline(
            meter_id=current.meter_id,
            period=current.period,
            bucket=current_bucket,
            expected=expected,
            spread=spread,
            n_samples=len(samples),
            usable=True,
            basis="primary",
            reason="",
        )

    # 3) 节假日回退：holiday 桶不足 → 同 daypart（或 all）的 workday 桶
    day_type, daypart = current_bucket.split("_", 1)
    reason_tail = ""
    if day_type == "holiday":
        fallback_order = (
            [f"workday_{daypart}"] if daypart != DAYPART_ALL else []
        ) + [f"workday_{DAYPART_ALL}"]
        for fallback_bucket in fallback_order:
            fb_samples = bucket_samples(fallback_bucket)
            if len(fb_samples) >= min_bucket_samples:
                expected, spread = _mean_spread([r.period_value for r in fb_samples])
                return BucketBaseline(
                    meter_id=current.meter_id,
                    period=current.period,
                    bucket=fallback_bucket,
                    expected=expected,
                    spread=spread,
                    n_samples=len(fb_samples),
                    usable=True,
                    basis="fallback",
                    reason=(
                        f"节假日桶 {current_bucket} 样本 {len(samples)} < "
                        f"{min_bucket_samples} 期，回退到工作日桶 "
                        f"{fallback_bucket}（basis=fallback，节假日不与工作日混用）"
                    ),
                )
        reason_tail = "；工作日回退桶亦不足"

    # 4) 仍不足 → 拒判（两级拒判的第二级：桶内样本不足）
    return BucketBaseline(
        meter_id=current.meter_id,
        period=current.period,
        bucket=current_bucket,
        expected=None,
        spread=0.0,
        n_samples=len(samples),
        usable=False,
        basis="primary",
        reason=(
            f"基线不足（{ABSTAIN_BASELINE_INSUFFICIENT}）：桶 {current_bucket} "
            f"样本 {len(samples)} < {min_bucket_samples} 期{reason_tail}，"
            f"不产出偏离倍数"
        ),
    )
