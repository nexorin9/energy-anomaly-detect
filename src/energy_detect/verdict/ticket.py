"""核查单结构化生成（id 35）：核查单是本产品真正的产物。

字段与 ``spec.md``「输出闭环（写回）」body 规范逐字对齐（17 字段，字段序即
:func:`~energy_detect.models.Ticket.to_body` 的导出序）：

``title / building_code / dept_code / meter_id / period / energy_type /
window_start / window_end / dev_ratio / direction / anomaly_type /
hypothesis[] / next_checks[] / evidence_rows[{ts,value,baseline,z,source_row}] /
detector_plan{detector_name,contamination,source} / reported_by / reported_at``

纪律（spec.md「AI 边界」+ 规则表 R6/R8 + 验收故事）：

* **三态闸门**：仅 ``verdict.outcome == 'anomaly'`` 出核查单——拒判
  （abstained）/ 坏表（known_fault）/ 正常（normal）一律 ``ValueError``
  显式拒绝，不静默产出；
* **措辞 fail-fast**：title / hypothesis / next_checks 命中
  :data:`BANNED_WORDS`（定性结论词禁令，与归因层
  ``verdict/attribution.py`` 同一口径，但本模块**独立持有、不 import**——
  归因层同事并行迭代中）即 ``ValueError`` 显式报错，绝不静默过滤：定性
  结论词不得出现在产物里，措辞只能是「疑似 / 候选原因 / 建议核查」；
* **detector_plan 留痕**：必须含 detector_name / contamination / source
  三项（取 ``verdict.detector_plan``），缺任一 → ``ValueError`` 显式报错，
  不猜测填充——核查单必须可复核这轮用了哪个检测器；
* **证据行可点回**：evidence_rows 逐条含 ts / value / baseline / z /
  source_row，取自 ``verdict.evidence_rows``（界面可据此点回抄表源行）；
* **机器初判标记**：产出的 Ticket 恒带 ``machine_preliminary=True``
  （措辞「机器初判 · 待人工复核」，与 ``gateway/fallback.py`` MARKER_TEXT
  同口径），证据行数即 ``len(ticket.evidence_rows)``；
* **候选原因上限 ≤3**（与归因层 max_candidates 一致）；next_checks 是逐条
  取证动作清单，数量可多于 hypothesis，但**不得为空**——核查单必须能被
  巡检班拿着去现场。

解耦说明：:func:`generate_ticket` 把 hypothesis / next_checks 作为显式参数
接收，由判定内核（id 11）接线归因结果（``verdict/attribution.py``）；本模块
不 import 归因层，也不写台账 / 不外发（派单经确认闸门 id 36 + ITSM 客户端
id 37，均不在本任务范围）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from ..models import CN_TZ, Ticket, Verdict

__all__ = [
    "BANNED_WORDS",
    "DETECTOR_PLAN_KEYS",
    "DIRECTION_LABELS",
    "ENERGY_TYPE_LABELS",
    "MACHINE_PRELIMINARY_MARKER",
    "MAX_HYPOTHESES",
    "SPEC_BODY_FIELDS",
    "derive_anomaly_type",
    "generate_ticket",
]

#: 定性结论词禁令（与归因层 ``verdict/attribution.py`` 的 BANNED_WORDS 同一
#: 口径；spec.md「AI 边界」：措辞只能是「疑似 / 候选原因 / 建议核查」）。
#: 独立持有同一份词表而不 import 归因层：两层纪律一致、并行迭代不互锁。
BANNED_WORDS: tuple[str, ...] = ("浪费", "违规", "偷用", "故障确诊", "盗用", "滥用")

#: 候选原因上限（与归因层 max_candidates 默认值一致）
MAX_HYPOTHESES = 3

#: detector_plan 必须留痕的三项（spec.md「输出闭环」body 规范）
DETECTOR_PLAN_KEYS: tuple[str, ...] = ("detector_name", "contamination", "source")

#: 计量类型 → 标题用中文（动力科口语：电 / 水 / 汽）
ENERGY_TYPE_LABELS: dict[str, str] = {
    "electric": "用电",
    "water": "用水",
    "steam": "用汽",
}

#: 方向 → 标题用中文（与 ``ui/detail_panel.py`` DirectionIndicator.LABELS、
#: ``cli.py`` 输出同口径：high=偏高 / low=偏低）
DIRECTION_LABELS: dict[str, str] = {"high": "偏高", "low": "偏低"}

#: 核查单恒带的机器初判标记措辞（与 ``gateway/fallback.py`` MARKER_TEXT 一致；
#: Ticket 上以 ``machine_preliminary=True`` 承载）
MACHINE_PRELIMINARY_MARKER = "机器初判 · 待人工复核"

#: spec.md「输出闭环」body 规范的 17 字段（序即导出序，测试逐字段比对用）
SPEC_BODY_FIELDS: tuple[str, ...] = (
    "title",
    "building_code",
    "dept_code",
    "meter_id",
    "period",
    "energy_type",
    "window_start",
    "window_end",
    "dev_ratio",
    "direction",
    "anomaly_type",
    "hypothesis",
    "next_checks",
    "evidence_rows",
    "detector_plan",
    "reported_by",
    "reported_at",
)


# --------------------------------------------------------------------------
# 形态 + 方向 → 金标准 anomaly_type 词表
# --------------------------------------------------------------------------


def _require_direction(direction: str) -> str:
    """方向归一（strip + lower）并校验 ∈ {high, low}；非法显式报错不猜。"""
    normalized = (direction or "").strip().lower()
    if normalized not in DIRECTION_LABELS:
        raise ValueError(
            f"direction 必须为 high/low（偏高/偏低），实为 {direction!r}"
        )
    return normalized


def derive_anomaly_type(shape: str, direction: str) -> str:
    """形态（id 29 ``classify_shape`` 产出）+ 方向 → 金标准 anomaly_type。

    映射（词表与 ``tests/gold/gold_cases.jsonl`` expected_anomaly_type 及
    ``verdict/attribution.py`` CANDIDATE_REASONS 键一致）：

    - ``step`` + high → ``step_up``；``step`` + low → ``step_down``；
    - ``drift`` → ``drift``；``spike`` → ``spike``；
      ``outlier_cluster`` → ``outlier_cluster``（方向不影响映射）；
    - 其余（``none`` / ``''`` / ``deviation`` 等）→ 按方向落
      ``deviation_high`` / ``deviation_low``（此时 direction 必须合法，
      否则 ``ValueError``——「按 direction」无从取值即显式报错）。

    注意：``constant`` 等坏表挂账形态不应走到核查单生成（三态闸门在
    :func:`generate_ticket` 已拦 ``known_fault``）；若仍传入，按「其余」
    落偏离词表，不做特判。
    """
    normalized_shape = (shape or "").strip().lower()
    if normalized_shape == "step":
        return "step_up" if _require_direction(direction) == "high" else "step_down"
    if normalized_shape in ("drift", "spike", "outlier_cluster"):
        return normalized_shape
    return "deviation_high" if _require_direction(direction) == "high" else "deviation_low"


# --------------------------------------------------------------------------
# 措辞与入参校验（fail-fast，不静默过滤）
# --------------------------------------------------------------------------


def _check_wording(text: str, field: str) -> None:
    """定性结论词禁令：命中任一词 → ``ValueError`` 显式报错（不静默过滤）。"""
    for word in BANNED_WORDS:
        if word in text:
            raise ValueError(
                f"{field} 命中定性结论词禁令「{word}」：{text!r}"
                "（措辞只能是「疑似 / 候选原因 / 建议核查」，fail-fast 不静默过滤）"
            )


def _validated_items(items: Iterable[Any], field: str) -> tuple[str, ...]:
    """字符串序列校验：必须可迭代、逐项为非空字符串；原样保留（不 strip 内容）。"""
    if isinstance(items, (str, bytes)):
        raise ValueError(f"{field} 必须是字符串序列（tuple[str, ...]），实为裸字符串 {items!r}")
    out: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, str):
            raise ValueError(
                f"{field}[{index}] 必须为字符串，实为 {type(item).__name__}"
            )
        if not item.strip():
            raise ValueError(f"{field}[{index}] 不得为空字符串")
        out.append(item)
    return tuple(out)


def _require_text(value: Any, field: str) -> str:
    """非空字符串校验（显式报错，不猜缺省）。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} 必须为非空字符串，实为 {value!r}")
    return value


# --------------------------------------------------------------------------
# 标题
# --------------------------------------------------------------------------


def build_title(meter_id: str, period: str, energy_type: str, direction: str) -> str:
    """核查单标题：``meter_id + period + 计量中文 + 方向中文 + 核查``。

    例：``E-M-201 2026-10 用电偏高核查``（与 tests 既有 fixture 同形）。
    """
    energy_label = ENERGY_TYPE_LABELS.get(energy_type)
    if energy_label is None:
        raise ValueError(
            f"未知计量类型 {energy_type!r}：无法生成标题（electric/water/steam）"
        )
    direction_label = DIRECTION_LABELS[_require_direction(direction)]
    return f"{meter_id} {period} {energy_label}{direction_label}核查"


# --------------------------------------------------------------------------
# 主入口：核查单结构化生成
# --------------------------------------------------------------------------


def generate_ticket(
    verdict: Verdict,
    hypothesis: tuple[str, ...],
    next_checks: tuple[str, ...],
    reported_by: str,
    window_start: str | None = None,
    window_end: str | None = None,
    reported_at: datetime | None = None,
) -> Ticket:
    """核查单结构化生成（核心产物；字段与 spec.md「输出闭环」body 逐字对齐）。

    Parameters
    ----------
    verdict : Verdict
        判定内核（id 11）产出的异常候选判定。``outcome`` 必须为 ``anomaly``；
        ``evidence_rows`` / ``detector_plan`` / ``shape`` / ``direction`` 等
        字段原样带入核查单。
    hypothesis : tuple[str, ...]
        候选原因（归因层产出，≤3 条；超上限 ``ValueError``）。由判定内核
        接线传入，本模块不 import 归因层（解耦）。
    next_checks : tuple[str, ...]
        逐条取证动作清单，数量可多于 hypothesis，但不得为空。
    reported_by : str
        报告人（非空）。
    window_start / window_end : str | None
        异常窗口起止（``YYYY-MM-DD`` 字面量）；缺省分别取证据行**首行 /
        末行** ``ts`` 的日期。
    reported_at : datetime | None
        报告时间；缺省 ``datetime.now(CN_TZ)``。

    Returns
    -------
    Ticket
        冻结核查单；``machine_preliminary=True``（「机器初判 · 待人工复核」），
        写回 body 走 :meth:`~energy_detect.models.Ticket.to_body`（17 字段，
        字段序与 spec 一致；detector_plan 收窄为三项留痕）。

    Raises
    ------
    ValueError
        任一纪律不满足即显式报错：outcome 非 anomaly / 无证据行 /
        detector_plan 缺失或缺三项 / direction 或 energy_type 非法 /
        hypothesis 超 3 条 / next_checks 为空 / 条目非字符串或空串 /
        title、hypothesis、next_checks 命中 :data:`BANNED_WORDS` /
        window_start、window_end、reported_by 为空 / reported_at 非 datetime。
        **不静默过滤、不猜测填充。**
    """
    # 1) 三态闸门：拒判 / 坏表 / 正常不出核查单
    if verdict.outcome != "anomaly":
        raise ValueError(
            f"verdict.outcome={verdict.outcome!r}：拒判（abstained）/ 坏表"
            "（known_fault）/ 正常（normal）不出核查单，仅 anomaly 候选可生成"
        )

    # 2) 证据行：至少一条，且逐条可点回抄表源行（原样带入）
    rows = tuple(verdict.evidence_rows)
    if not rows:
        raise ValueError(
            f"verdict 无证据行（meter_id={verdict.meter_id!r}）："
            "核查单必须至少带一条证据行"
        )

    # 3) detector_plan 留痕：三项必须齐，缺任一显式报错（不猜测填充）
    plan = verdict.detector_plan
    if plan is None:
        raise ValueError(
            f"判定缺少 detector_plan 留痕（meter_id={verdict.meter_id!r}）："
            "核查单必须可复核这轮用了哪个检测器"
        )
    if not isinstance(plan, dict):
        raise ValueError(
            f"detector_plan 必须为 dict，实为 {type(plan).__name__}"
        )
    missing = [key for key in DETECTOR_PLAN_KEYS if key not in plan]
    if missing:
        raise ValueError(
            f"detector_plan 缺少留痕字段 {missing}（三项必须齐："
            "detector_name / contamination / source，不猜测填充）"
        )

    # 4) 标题依赖：方向与计量类型必须合法
    direction = _require_direction(verdict.direction)
    title = build_title(verdict.meter_id, verdict.period, verdict.energy_type, direction)

    # 5) hypothesis / next_checks：上限、非空、措辞 fail-fast
    hyp = _validated_items(hypothesis, "hypothesis")
    checks = _validated_items(next_checks, "next_checks")
    if len(hyp) > MAX_HYPOTHESES:
        raise ValueError(
            f"候选原因上限 {MAX_HYPOTHESES} 条（与归因层一致），实为 {len(hyp)} 条"
        )
    if not checks:
        raise ValueError(
            "next_checks 不得为空：核查单必须能被巡检班拿着去现场"
        )
    _check_wording(title, "title")
    for item in hyp:
        _check_wording(item, "hypothesis")
    for item in checks:
        _check_wording(item, "next_checks")

    # 6) 窗口缺省：取证据行首行 / 末行 ts 的日期（YYYY-MM-DD）
    if window_start is None:
        window_start = rows[0].ts.strftime("%Y-%m-%d")
    if window_end is None:
        window_end = rows[-1].ts.strftime("%Y-%m-%d")
    _require_text(window_start, "window_start")
    _require_text(window_end, "window_end")

    # 7) 报告人与报告时间
    _require_text(reported_by, "reported_by")
    if reported_at is None:
        reported_at = datetime.now(CN_TZ)
    if not isinstance(reported_at, datetime):
        raise ValueError(
            f"reported_at 必须为 datetime，实为 {type(reported_at).__name__}"
        )

    # 8) 组装 Ticket（机器初判标记恒 True；detector_plan 浅拷贝防外部改动）
    return Ticket(
        title=title,
        building_code=verdict.building_code,
        dept_code=verdict.dept_code,
        meter_id=verdict.meter_id,
        period=verdict.period,
        energy_type=verdict.energy_type,
        window_start=window_start,
        window_end=window_end,
        dev_ratio=verdict.dev_ratio,
        direction=direction,
        anomaly_type=derive_anomaly_type(verdict.shape, verdict.direction),
        hypothesis=hyp,
        next_checks=checks,
        evidence_rows=rows,
        detector_plan=dict(plan),
        reported_by=reported_by,
        reported_at=reported_at,
        machine_preliminary=True,
    )
