# -*- coding: utf-8 -*-
"""实体绑定与换表点分段（Task 7）。

源产品全链路没有业务实体概念（``pyod/utils/ad_engine.py:742 analyze_results``
的 ``index`` 只是行号），实体绑定是本轮新建能力：把「哪块表计、哪栋楼、
哪一期」钉死，并让基线在换表点处分段——否则倍率一变就把阶跃误判成用能
异常（spec.md R1）。

本模块只依赖 ``models.py`` 与标准库，提供：

- :func:`normalize_code`：楼栋 / 科室 / 表计编号归一（去首尾空格 + 全角转
  半角 + 大小写归一）。``MeterReading`` 原文不动，匹配与分组一律按归一码；
- :func:`bind_entity`：唯一键校验（``meter_id + building_code + period``）。
  编号缺失或一表多号 → 「实体未绑定」（金标准词表 ``entity_unbound``），
  **不猜不合并**；
- :func:`segment_by_changes`：按 ``MeterChange.change_date`` 把有序读数切成
  段，**跨段不比对**（段内才允许算基线）；
- :func:`detect_change_step`：换表阶跃判定（R1）——换表点前后 2 期
  ``period_value`` 比值突变超阈 → True，判「换表事件」（金标准坏表词表
  ``meter_change_step``），**不判用能异常**；
- :func:`check_multiplier_consistency`：倍率校验（R2）——``cum_value`` 差分
  × ``multiplier`` ≠ ``period_value``（相对容差 1e-6）→ False，判定层按
  「口径不明」（``caliber_ambiguous``）拒判，不出判定。

拒判 / 坏表词表与 task 5 已落盘的 ``tests/gold/gold_cases.jsonl`` 中
``expected_abstain_reason`` / ``expected_fault_type`` 命名一致。本文件只固化
本任务用到的常量，完整词表以金标准文件为准（避免与 verdict/ 重复定义）。
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass

from ..models import MeterChange, MeterReading

# --------------------------------------------------------------------------
# 金标准词表（命名与 tests/gold/gold_cases.jsonl 一致）
# --------------------------------------------------------------------------

#: 拒判原因：实体未绑定（编号缺失或一表多号，见 spec.md「权威数据源 / 实体绑定」）
ABSTAIN_ENTITY_UNBOUND = "entity_unbound"
#: 拒判原因：口径不明（R2 倍率错配；平台 / 抄表口径冲突由判定层另行合并）
ABSTAIN_CALIBER_AMBIGUOUS = "caliber_ambiguous"
#: 拒判原因：基线不足（R7，有效历史 < 6 期；由 baseline.compute_bucket_baseline 消费）
ABSTAIN_BASELINE_INSUFFICIENT = "baseline_insufficient"
#: 坏表类型：换表阶跃（R1，换表点前后用量比值突变）
FAULT_METER_CHANGE_STEP = "meter_change_step"

#: 绑定失败细粒度原因（判定层拒判枚举统一为 ``entity_unbound``）
REASON_MISSING_METER_ID = "missing_meter_id"
REASON_MULTI_METER_NO = "multi_meter_no"

#: 倍率校验相对容差（spec.md R2：「容差 1e-6 相对」）
MULTIPLIER_REL_TOL = 1e-6


@dataclass(frozen=True)
class BindingResult:
    """一次实体绑定校验的结果。

    ``reason`` 为细粒度原因（``missing_meter_id`` / ``multi_meter_no`` / 空）；
    ``bound=False`` 时 :attr:`abstain_reason` 映射到拒判枚举 ``entity_unbound``，
    供判定层（verdict/abstain.py）直接取用。
    """

    bound: bool
    reason: str
    detail: str

    @property
    def abstain_reason(self) -> str:
        """拒判原因枚举：未绑定 → ``entity_unbound``；已绑定 → 空串。"""
        return ABSTAIN_ENTITY_UNBOUND if not self.bound else ""


def normalize_code(name: str) -> str:
    """编号 / 名称归一码：去首尾空格 + 全角转半角 + 大小写归一。

    - 全角转半角用 NFKC（``Ｅ２０１`` → ``E201``、全角空格 ``　`` → 空格）；
      生僻字（``䶮`` / ``𬭸`` 等）无兼容分解，原样保留；
    - 只去**首尾**空格，内部空格不合并（楼栋原文可能含内部空格）；
    - ``MeterReading`` 的原文字段不动，归一码只用于匹配与分组键。
    """
    if name is None:
        return ""
    text = unicodedata.normalize("NFKC", str(name))
    return text.strip().lower()


def entity_key(reading: MeterReading) -> tuple[str, str, str]:
    """唯一键：``(归一 meter_id, 归一 building_code, period)``。

    楼栋与科室保留抄表原文（``MeterReading`` 字段不动），此处按归一码比对。
    """
    return (
        normalize_code(reading.meter_id),
        normalize_code(reading.building_code),
        reading.period,
    )


def bind_entity(readings: list[MeterReading]) -> BindingResult:
    """校验一组读数的实体绑定（唯一键 = meter_id + building_code + period）。

    三条纪律（spec.md「权威数据源 / 实体绑定」）：

    1. **编号缺失**：任一读数归一后 ``meter_id`` 为空 → 未绑定
       （``missing_meter_id``）；
    2. **一表多号**：同一（归一 building_code, 归一 dept_code, energy_type）
       分组内出现多个不同表计编号 → 未绑定（``multi_meter_no``）。匹配按
       归一码进行，大小写 / 空格 / 全角差异不算多号；
    3. **不猜不合并**：失败时不任选一个编号「猜」实体，也不把多号合并成
       一块表；判定层按 ``entity_unbound`` 拒判。

    常规用法是传入**一个计量点**的全部读数（历史 + 本期）；整组一起校验，
    任一分组违反即整组判未绑定。空输入抛 ``ValueError``（与 batch 编排同口径）。
    """
    if not readings:
        raise ValueError("读数组为空，无法绑定实体")

    # 1) 编号缺失
    for index, reading in enumerate(readings):
        if not normalize_code(reading.meter_id):
            return BindingResult(
                bound=False,
                reason=REASON_MISSING_METER_ID,
                detail=(
                    f"第 {index + 1} 条读数（source_row={reading.source_row}）"
                    f"meter_id 为空：实体未绑定（{ABSTAIN_ENTITY_UNBOUND}），"
                    f"不猜不合并"
                ),
            )

    # 2) 一表多号：按（归一楼栋, 归一科室, 计量类型）分组看编号是否唯一
    #    歧义判定按归一码；detail 展示抄表原文编号，便于回台账核对。
    groups: dict[tuple[str, str, str], set[str]] = {}
    originals: dict[tuple[str, str, str], set[str]] = {}
    for reading in readings:
        key = (
            normalize_code(reading.building_code),
            normalize_code(reading.dept_code),
            reading.energy_type,
        )
        groups.setdefault(key, set()).add(normalize_code(reading.meter_id))
        originals.setdefault(key, set()).add(reading.meter_id.strip())
    ambiguous = {key: ids for key, ids in groups.items() if len(ids) > 1}
    if ambiguous:
        key, ids = next(iter(ambiguous.items()))
        return BindingResult(
            bound=False,
            reason=REASON_MULTI_METER_NO,
            detail=(
                f"一表多号：楼栋={key[0]!r} 科室={key[1]!r} "
                f"计量类型={key[2]!r} 下出现多个表计编号 "
                f"{sorted(originals[key])}"
                f"（共 {len(ambiguous)} 组歧义）：实体未绑定"
                f"（{ABSTAIN_ENTITY_UNBOUND}），不猜不合并"
            ),
        )

    # 3) 正常绑定
    meter_ids = sorted({r.meter_id.strip() for r in readings})
    periods = sorted({r.period for r in readings})
    return BindingResult(
        bound=True,
        reason="",
        detail=(
            f"实体绑定成功：表计编号 {','.join(meter_ids)}，共 {len(readings)} 条"
            f"读数 / {len(periods)} 期；唯一键 meter_id+building_code+period"
        ),
    )


def segment_by_changes(
    readings: list[MeterReading],
    changes: list[MeterChange],
) -> list[list[MeterReading]]:
    """按换表点把有序读数切成段；**跨段不比对**。

    语义：

    - 读数按 ``read_ts`` 升序（输入本应有序，排序是兜底，段内保持时间序）；
    - 只有 ``meter_id`` 与读数编号匹配（归一码）的换表记录才生效，
      其他表的换表记录不切本组读数；
    - 读数 ``read_ts`` **落在或晚于** ``change_date`` → 归入新段（新表自
      换表日起算）；否则留在当前段；
    - 不产出空段；``changes`` 为空 → 整串一段；``readings`` 为空 → ``[]``。

    基线只能在同一段内计算（见 ``compute_baseline(segment=...)`` 与
    ``compute_bucket_baseline``）；本函数不猜换表点两侧读数的归属。
    """
    if not readings:
        return []
    ordered = sorted(readings, key=lambda r: r.read_ts)
    meter_ids = {normalize_code(r.meter_id) for r in ordered}
    meter_ids.discard("")
    relevant = sorted(
        (c for c in changes if normalize_code(c.meter_id) in meter_ids),
        key=lambda c: c.change_date,
    )
    if not relevant:
        return [ordered]

    segments: list[list[MeterReading]] = []
    current: list[MeterReading] = []
    for reading in ordered:
        # 换表点不晚于该读数 → 先切段（新读数归入新段）
        while relevant and reading.read_ts >= relevant[0].change_date:
            relevant.pop(0)
            if current:
                segments.append(current)
                current = []
        current.append(reading)
    if current:
        segments.append(current)
    return segments


def detect_change_step(
    history: list[MeterReading],
    current: MeterReading,
    changes: list[MeterChange],
    step_ratio: float = 2.0,
) -> bool:
    """换表阶跃判定（spec.md R1）。

    同时满足两条才返回 True：

    1. 存在**覆盖该期间**的换表记录：``meter_id`` 与本期读数一致（归一码），
       且 ``change_date`` 不晚于本期 ``read_ts``，并在「历史 + 本期」的有序
       序列两侧都能切出读数；
    2. 换表点前后 2 期 ``period_value`` 比值突变超 ``step_ratio``：双向取
       ``max(前/后, 后/前) > step_ratio``（升 / 降阶跃都算）；任一侧
       ``period_value <= 0`` 时比值不成立，按无突变处理。

    True 判「换表事件」（金标准坏表词表 ``meter_change_step``），由判定层走
    「已知异常 · 挂账」分支，**不判用能异常**——否则一次倍率 / 换表就会把
    阶跃灌进巡检班的待核查队列。``history`` 中其他表计的读数被忽略。
    """
    cur_meter = normalize_code(current.meter_id)
    series = sorted(
        (r for r in [*history, current] if normalize_code(r.meter_id) == cur_meter),
        key=lambda r: r.read_ts,
    )
    for change in changes:
        if normalize_code(change.meter_id) != cur_meter:
            continue
        if change.change_date > current.read_ts:
            continue  # 换表尚未发生，不覆盖本期
        before = [r for r in series if r.read_ts < change.change_date]
        after = [r for r in series if r.read_ts >= change.change_date]
        if not before or not after:
            continue  # 换表点两侧没有读数，无法判定突变
        v_before = before[-1].period_value
        v_after = after[0].period_value
        if v_before <= 0 or v_after <= 0:
            continue
        ratio = max(v_before / v_after, v_after / v_before)
        if ratio > step_ratio:
            return True
    return False


def check_multiplier_consistency(
    prev: MeterReading | None,
    current: MeterReading,
) -> bool:
    """倍率自洽校验（spec.md R2）。

    校验关系：``(current.cum_value - prev.cum_value) * current.multiplier``
    应等于 ``current.period_value``（相对容差 1e-6，见 :data:`MULTIPLIER_REL_TOL`）。
    不一致 → False，判定层按「口径不明」（``caliber_ambiguous``）拒判，
    **不出判定**——把口径不明硬判成异常，正是这类工具最常见的翻车方式。

    ``prev`` 为 None（段内首期）→ True：无法校验，不算错配（不猜不合并）。
    ``prev`` 必须是**同一段内**的上一期读数；换表点应先经
    :func:`segment_by_changes` 分段，跨段差分不是本函数的职责。
    """
    if prev is None:
        return True
    expected = (current.cum_value - prev.cum_value) * current.multiplier
    return math.isclose(expected, current.period_value, rel_tol=MULTIPLIER_REL_TOL)


__all__ = [
    "ABSTAIN_ENTITY_UNBOUND",
    "ABSTAIN_CALIBER_AMBIGUOUS",
    "ABSTAIN_BASELINE_INSUFFICIENT",
    "FAULT_METER_CHANGE_STEP",
    "REASON_MISSING_METER_ID",
    "REASON_MULTI_METER_NO",
    "MULTIPLIER_REL_TOL",
    "BindingResult",
    "normalize_code",
    "entity_key",
    "bind_entity",
    "segment_by_changes",
    "detect_change_step",
    "check_multiplier_consistency",
]
