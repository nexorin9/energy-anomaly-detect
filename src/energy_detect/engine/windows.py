"""滑窗管线 + 窗口分回时间戳（Task 23）。

源产品在这一层是成熟实现：``github_ref/pyod/pyod/models/_ts_utils.py:28
sliding_windows`` 与 ``:50 map_scores_to_timestamps``。本轮**改写的是语义**
——源映射回行号，我们映射回院内三元组 ``(meter_id, 期间, 窗口起止)``，
因为界面证据行与工单字段都要用真实时间窗而不是行号。

对照纪律（build_mode=adapt）：``tests/test_windows.py`` 内联复刻源
``_ts_utils.py:28/:50`` 的算法做对照基线，断言同一分数序列下窗口起止与
时间戳映射**逐点一致**（max 与 mean 两种聚合都对照）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..models import MeterReading


@dataclass(frozen=True)
class Window:
    """一个滑窗：窗口内首行可点回抄表源行号。"""

    meter_id: str
    period: str  # 窗口末行所属期间
    window_start: datetime  # 窗口首行 read_ts
    window_end: datetime  # 窗口末行 read_ts
    start_idx: int  # 窗口内首行在有序读数中的下标
    source_row: int  # 窗口内首行的抄表源行号
    values: tuple[float, ...]

    @property
    def size(self) -> int:
        return len(self.values)


def window_params_for(granularity: str) -> tuple[int, int]:
    """窗口长度与步长按 id 22 的采样粒度定（经验推断，待动力科确认）。

    - monthly：窗 3 期（一个季度）、步长 1；
    - daily：窗 7 点（一周）、步长 1。
    """
    if granularity == "daily":
        return 7, 1
    return 3, 1


def sliding_windows(
    readings: list[MeterReading],
    window_size: int,
    step: int = 1,
    change_boundaries: list[datetime] | None = None,
) -> tuple[list[Window], int]:
    """对一块表计的有序读数生成滑窗。

    窗口数语义与 ``_ts_utils.py:28 sliding_windows`` 对齐：
    ``n_windows = max(0, (n - window_size) // step + 1)``，窗口 i 从
    ``i * step`` 起取 ``window_size`` 个采样点。

    **窗口不得跨换表点边界**：``change_boundaries`` 中落在窗口内部
    （首末行之间，不含窗口首行当日期当口）的换表点，使该窗口直接丢弃
    并计入返回的丢弃数——避免跨段比对（spec.md R1）。

    返回 ``(windows, dropped_count)``。
    """
    if window_size < 1:
        raise ValueError(f"window_size 必须 ≥ 1，实为 {window_size}")
    if step < 1:
        raise ValueError(f"step 必须 ≥ 1，实为 {step}")
    ordered = sorted(readings, key=lambda r: r.read_ts)
    n = len(ordered)
    n_windows = max(0, (n - window_size) // step + 1)

    boundaries = sorted(change_boundaries or [])
    windows: list[Window] = []
    dropped = 0
    for i in range(n_windows):
        start = i * step
        end = start + window_size  #  exclusive
        chunk = ordered[start:end]
        if not chunk:
            continue
        first_ts = chunk[0].read_ts
        last_ts = chunk[-1].read_ts
        # 跨换表点判定：边界严格落在窗口首行之后、末行之前（含末行当口）
        crosses = any(
            first_ts < boundary <= last_ts for boundary in boundaries
        )
        if crosses:
            dropped += 1
            continue
        windows.append(
            Window(
                meter_id=chunk[0].meter_id,
                period=chunk[-1].period,
                window_start=first_ts,
                window_end=last_ts,
                start_idx=start,
                source_row=chunk[0].source_row,
                values=tuple(r.period_value for r in chunk),
            )
        )
    return windows, dropped


def map_window_scores(
    readings: list[MeterReading],
    windows: list[Window],
    window_scores: list[float],
    aggregation: str = "max",
) -> tuple[list[float | None], list[bool]]:
    """把窗口分映射回逐采样点（院内三元组语义的时间轴）。

    与 ``_ts_utils.py:50 map_scores_to_timestamps`` 语义对照：
    ``aggregation='max'`` 取覆盖该点的窗口最大分；``'mean'`` 取均值；
    无窗口覆盖的点为 ``None`` 且 ``valid_mask=False``。

    返回 ``(scores, valid_mask)``，长度 = len(readings)（按 read_ts 升序）。
    """
    if aggregation not in ("max", "mean"):
        raise ValueError(f"aggregation 只支持 max/mean，实为 {aggregation!r}")
    if len(windows) != len(window_scores):
        raise ValueError(
            f"窗口数 {len(windows)} 与分数数 {len(window_scores)} 不一致"
        )
    ordered = sorted(readings, key=lambda r: r.read_ts)
    n = len(ordered)
    scores: list[float | None] = [None] * n
    totals = [0.0] * n
    counts = [0] * n

    for window, score in zip(windows, window_scores):
        start = window.start_idx
        end = start + window.size
        for j in range(start, min(end, n)):
            if aggregation == "max":
                if scores[j] is None or score > scores[j]:  # type: operator-arg-type
                    scores[j] = score
            else:
                totals[j] += score
                counts[j] += 1

    if aggregation == "mean":
        for j in range(n):
            if counts[j] > 0:
                scores[j] = totals[j] / counts[j]

    valid_mask = [s is not None for s in scores]
    return scores, valid_mask


__all__ = [
    "Window",
    "map_window_scores",
    "sliding_windows",
    "window_params_for",
]