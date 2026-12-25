"""多检测器投票共识 + 检测计划自审 + 污染度回调（id 31）。

单个检测器的判定不可靠。源产品证据（只读语义参照，产品代码不 import）：

* ``github_ref/pyod/pyod/utils/_quality_metrics.py:423 compute_consensus``：
  秩平均共识分 + 多数投票 + 成对 Spearman 一致性；
* ``github_ref/pyod/pyod/utils/ad_engine.py:892 suggest_next_step`` 的
  污染度回调分支（漏报 → ``adjust_contamination_up``；误报多 →
  ``adjust_contamination_down``；anomaly_ratio>0.3 → 降）。

本轮纪律：

* **一致命中才进共识**：所有成功检测器都标同一窗 → ``flagged``；
  少数命中（≥1 但非全部）→ ``weak_signal`` 降权保留，不硬判；全 0 → 都不进；
* **污染度回调不得静默**：按往次现场结论（经验库 ``PastConclusion``）与
  误报计数调整 contamination，每次调整都产出记录（内核写审计，id 11）；
* **计划自审可注入**：``audit_plan_match`` 默认做轻量结构检查；
  id 8 ``planning.audit_plan`` 建成后由内核以 ``auditor`` 回调接线，
  本模块**不 import engine/planning.py**（并行建设中，避免循环依赖）。

纯函数模块：无 I/O、不写台账、不连模型。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence

# --------------------------------------------------------------------------
# 投票共识
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ConsensusResult:
    """一次多检测器投票的共识结果。

    * ``flagged``：一致命中（所有成功检测器都标）的窗口下标；
    * ``weak_signal``：少数命中（≥1 但非全部）降权保留的「弱信号」窗口；
    * ``scores``：逐窗共识分 = 命中票数 / 检测器数（无逐检测器分数入参时
      以票比作秩平均的代理，值域 [0,1]，越高越异常）；
    * ``n_detectors``：参与投票的成功检测器数；
    * ``agreement_note``：一句话共识说明（界面与台账可见，不静默）。
    """

    flagged: tuple[int, ...]
    weak_signal: tuple[int, ...]
    scores: tuple[float, ...]
    n_detectors: int
    agreement_note: str

    def __post_init__(self) -> None:
        if self.n_detectors < 0:
            raise ValueError(f"n_detectors 不能为负，实为 {self.n_detectors}")
        for name in ("flagged", "weak_signal"):
            indices = getattr(self, name)
            for idx in indices:
                if not (0 <= idx < len(self.scores)):
                    raise ValueError(f"{name} 下标 {idx} 越出 n_windows={len(self.scores)}")
        overlap = set(self.flagged) & set(self.weak_signal)
        if overlap:
            raise ValueError(f"flagged 与 weak_signal 不得重叠：{sorted(overlap)}")


def vote(per_detector_labels: Sequence[Sequence[int]], n_windows: int) -> ConsensusResult:
    """多检测器投票共识。

    参数：

    * ``per_detector_labels``：每个成功检测器一个「命中窗口下标」序列
      （稀疏标签表示；空序列 = 该检测器全 0）；
    * ``n_windows``：窗口总数。

    规则：一致命中（票数 == 检测器数）→ ``flagged``；少数命中
    （1 ≤ 票数 < 检测器数）→ ``weak_signal`` 降权保留；全 0 → 都不进。
    下标越界显式报错，不猜测截断。
    """
    if n_windows < 0:
        raise ValueError(f"n_windows 不能为负，实为 {n_windows}")
    n_detectors = len(per_detector_labels)
    counts = [0] * n_windows
    for detector_no, flags in enumerate(per_detector_labels):
        seen: set[int] = set()
        for idx in flags:
            i = int(idx)
            if not (0 <= i < n_windows):
                raise ValueError(
                    f"检测器 #{detector_no} 命中下标 {i} 越出 n_windows={n_windows}"
                )
            if i in seen:  # 同一检测器重复标同一窗只计一票
                continue
            seen.add(i)
            counts[i] += 1

    flagged = tuple(i for i in range(n_windows) if n_detectors > 0 and counts[i] == n_detectors)
    weak_signal = tuple(i for i in range(n_windows) if 0 < counts[i] < n_detectors)
    scores = tuple(
        (counts[i] / n_detectors) if n_detectors else 0.0 for i in range(n_windows)
    )
    if n_detectors == 0:
        note = "无成功检测器：共识为空，本批不出判定（不硬判）"
    else:
        note = (
            f"{n_detectors} 个检测器投票：一致命中 {len(flagged)} 窗，"
            f"少数命中（弱信号，降权保留待人工复核）{len(weak_signal)} 窗"
        )
    return ConsensusResult(
        flagged=flagged,
        weak_signal=weak_signal,
        scores=scores,
        n_detectors=n_detectors,
        agreement_note=note,
    )


# --------------------------------------------------------------------------
# 污染度回调（按往次现场结论调整；不得静默）
# --------------------------------------------------------------------------

#: 往次结论含「误报」：每条 ×0.8（经验推断，待动力科确认）
_FALSE_POSITIVE_FACTOR = 0.8
#: 往次结论含「确认异常」：每条 ×1.1 微升（经验推断）
_CONFIRMED_ANOMALY_BOOST = 1.1
#: 误报计数每条降 5% 当前值，最多按 5 条计（经验推断）
_FALSE_POSITIVE_COUNT_STEP = 0.05
_FALSE_POSITIVE_COUNT_CAP = 5


def _conclusion_text(item: Any) -> str:
    """往次结论文本：兼容 ``PastConclusion`` 对象与 dict 两种形态。"""
    if isinstance(item, dict):
        return str(item.get("conclusion") or "")
    return str(getattr(item, "conclusion", "") or "")


def adjust_contamination(
    base: float,
    past_conclusions: Sequence[Any],
    false_positive_count: int = 0,
    min_c: float = 0.02,
    max_c: float = 0.30,
) -> tuple[float, list[str]]:
    """按往次现场结论回调污染度，返回 ``(新值, 调整记录列表)``。

    规则（经验推断，阈值注释待动力科确认）：

    * 往次结论 ``conclusion`` 含「误报」→ 降（每条 ×0.8）；
    * 含「确认异常」→ 维持或微升（每条 ×1.1）；
    * ``false_positive_count > 0`` → 按比例降（每条 -5%，至多按 5 条计）；
    * 结果截断到 ``[min_c, max_c]``；截断本身也进调整记录。

    **调整不得静默**：只要动了值（含截断），记录列表就非空，由内核写审计。
    """
    c = float(base)
    records: list[str] = []

    conclusions = [_conclusion_text(item) for item in (past_conclusions or ())]
    fp_hits = sum(1 for t in conclusions if "误报" in t)
    confirmed_hits = sum(1 for t in conclusions if "确认异常" in t)

    if fp_hits:
        new_c = c * (_FALSE_POSITIVE_FACTOR ** fp_hits)
        records.append(
            f"往次结论含「误报」×{fp_hits}：污染度 {c:.4f} → {new_c:.4f}"
            f"（每条 ×{_FALSE_POSITIVE_FACTOR}，经验推断）"
        )
        c = new_c

    if false_positive_count > 0:
        n = min(false_positive_count, _FALSE_POSITIVE_COUNT_CAP)
        new_c = c * (1.0 - _FALSE_POSITIVE_COUNT_STEP * n)
        records.append(
            f"本轮误报计数 {false_positive_count}（按 {n} 条计）："
            f"污染度 {c:.4f} → {new_c:.4f}"
            f"（每条 -{_FALSE_POSITIVE_COUNT_STEP:.0%}，经验推断）"
        )
        c = new_c

    if confirmed_hits:
        new_c = c * (_CONFIRMED_ANOMALY_BOOST ** confirmed_hits)
        records.append(
            f"往次结论含「确认异常」×{confirmed_hits}：污染度 {c:.4f} → {new_c:.4f}"
            f"（每条 ×{_CONFIRMED_ANOMALY_BOOST}，维持或微升，经验推断）"
        )
        c = new_c

    if c < min_c:
        records.append(f"下限截断：{c:.4f} → {min_c:.4f}（min_c）")
        c = min_c
    elif c > max_c:
        records.append(f"上限截断：{c:.4f} → {max_c:.4f}（max_c）")
        c = max_c

    return c, records


# --------------------------------------------------------------------------
# 检测计划自审（可注入 auditor，与 id 8 planning 解耦）
# --------------------------------------------------------------------------


def audit_plan_match(
    plan: dict,
    profile: dict,
    auditor: Callable[[dict, dict], Sequence[str]] | None = None,
) -> list[str]:
    """检测计划自审：计划是否与画像匹配，返回问题列表（空 = 通过）。

    * ``auditor`` 给出时以其返回的问题列表为准（id 8 ``planning.audit_plan``
      后续由内核接线，承担模态 / 季节性 / 历史长度的画像匹配检查）；
    * 默认轻量检查（不 import planning，避免循环依赖）：
      ``detector_name`` 非空、``contamination ∈ (0, 0.5)`` 开区间、
      ``priority`` 为正整数（1 起，1 = 最高优先）。
    """
    if auditor is not None:
        return [str(issue) for issue in (auditor(plan, profile) or ())]

    if not isinstance(plan, dict):
        return [f"plan 必须是 dict，实为 {type(plan).__name__}"]

    issues: list[str] = []
    name = str(plan.get("detector_name") or "").strip()
    if not name:
        issues.append("计划缺少 detector_name")

    contamination = plan.get("contamination")
    if (
        isinstance(contamination, bool)
        or not isinstance(contamination, (int, float))
        or not (0.0 < float(contamination) < 0.5)
    ):
        issues.append(
            f"contamination 必须在 (0, 0.5) 开区间，实为 {contamination!r}"
        )

    if "priority" not in plan:
        issues.append("计划缺少 priority（正整数，1 起）")
    else:
        priority = plan["priority"]
        if isinstance(priority, bool) or not isinstance(priority, int) or priority < 1:
            issues.append(f"priority 必须为正整数（1 起），实为 {priority!r}")

    return issues


__all__ = [
    "ConsensusResult",
    "adjust_contamination",
    "audit_plan_match",
    "vote",
]