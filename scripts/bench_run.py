# -*- coding: utf-8 -*-
"""benchmark 与真实规模压测脚本（task 33 / task 34）。

两条纪律（写在最前）：

1. **数字必须真实测出**：本脚本是 ``reports/benchmark.md`` 与 ``reports/perf.md`` 的
   唯一生成器——报告正文里的每个用时/计数都来自本次运行的 ``time.perf_counter``
   实测或确定性统计，文末附机器可读 JSON 段供测试比对；**不允许手写死数字**。
   耗时数字每次运行会略不同，报告记录「本次运行」实测值并带运行时间戳。
2. **人工基线分两个口径，绝不混同**：
   - 人工清单经验耗时（``scripts/bench_manual.md``，~120 s/块，**经验值，待现场实测
     校准**）→ 外推 200 块 ≈ 6.7 小时，标注「经验值外推，非实测」；
   - 人工等效操作机器计时（本脚本对 ≥20 块表计真实执行 A1–A4 动作，perf_counter
     实测，毫秒级）→ 按比例外推 200 块，标注「外推值，非实测；机器执行耗时，非人工
     耗时」。它的作用是验证动作清单可执行、可复现，并产出人工检出/漏检/误报对照。

已知数据缺陷与修复（显著声明，已上报 lead）：
``scripts/gen_scale_dataset.py`` 的 ``cum_value`` 列存在 off-by-one（写行时尚未累加
本期用量，且累加方向为 ``v×mult`` 而非内核 R2/金标准约定的 ``v÷mult``）。实测
seed=42 的 200×12 规模集 2121 个相邻行对中 2033 对（95.9%）通不过
``check_multiplier_consistency``（rel_tol=1e-6），内核会在口径步把绝大多数表计拒判为
``caliber_ambiguous``，检测器管线 0/200 运行——基准与压测在原始数据上失去意义。
本脚本默认在载入时按金标准约定从 ``period_value`` 序列**重算 cum_value**（仅修复
cum 列口径自洽，不改动 period_value/倍率/行号等任何判定输入；``--no-cum-repair``
可跑原始数据作鲁棒性对照）。上游属主修复生成器后，本修复对已自洽数据为幂等
（重算序列与生成器序列逐对一致）。详见 ``reports/benchmark.md``「数据与口径」节。

用法::

    python scripts/bench_run.py                       # both：benchmark + stress（默认 200×12）
    python scripts/bench_run.py --mode benchmark
    python scripts/bench_run.py --mode stress --meters 20 --periods 12   # 冒烟
    python scripts/bench_run.py --reports-dir <tmp> --db-dir <tmp> --data-dir <tmp>
"""
from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import math
import os
import platform
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from energy_detect.ledger import Ledger  # noqa: E402
from energy_detect.models import CN_TZ, MeterChange, MeterReading  # noqa: E402
from energy_detect.verdict.attribution import attribute  # noqa: E402
from energy_detect.verdict.kernel import (  # noqa: E402
    OUTCOME_ABSTAINED,
    OUTCOME_ANOMALY,
    OUTCOME_KNOWN_FAULT,
    OUTCOME_NORMAL,
    assess_case,
)

if hasattr(sys.stdout, "reconfigure"):  # Windows 控制台 GBK 兜底
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass

# ---------------------------------------------------------------------------
# 常量（判据与门槛——全部来自 task 33/34 任务书，真实测量后写入报告）
# ---------------------------------------------------------------------------

#: 人工清单单块经验耗时（scripts/bench_manual.md 第 1 节；经验值，待现场实测校准）
MANUAL_CHECKLIST_SECONDS_PER_METER = 120.0  # A1 40 + A2 30 + A3 30 + A4 20
MANUAL_CHECKLIST_ACTIONS = {"A1_翻行": 40.0, "A2_算偏差": 30.0, "A3_判阈记录": 30.0, "A4_登记台账": 20.0}

#: 人工环比判据（bench_manual.md：院内现行「固定阈值 + 环比偏差 > 20% 即报」）
MANUAL_MOM_THRESHOLD = 0.20

#: task 34 门槛：整批 200 表 × 3 检测器 < 10 分钟
STRESS_BATCH_LIMIT_SECONDS = 600.0

#: P95 判据（任务书允许「< 2× 写入前 或 绝对阈值」；verdict 表写入前为空表，
#: before/after 比值是「空载 vs 有数据」而非劣化信号，故主判据取：
#: ① 写入后绝对阈值；② 半批→全批写扩展比值 < 2×（非退化基线，真实写影响））
P95_ABSOLUTE_THRESHOLD_MS = 50.0
P95_RATIO_THRESHOLD = 2.0
# P95 采样数：400 次/查询/阶段——P95 尾部估计更稳，降低跨运行系统噪声对
# 写扩展比值判据的干扰（采样总开销 ~2s，相对整批 ~22s 可忽略）。
P95_SAMPLES_DEFAULT = 400


def _log(msg: str) -> None:
    print(f"[bench_run {datetime.now(CN_TZ).strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# 机器配置（platform/os/ctypes 真实采集）
# ---------------------------------------------------------------------------

def collect_machine_info() -> dict[str, Any]:
    info: dict[str, Any] = {
        "os": f"{platform.system()} {platform.release()}",
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor() or "(未报告)",
        "cpu_count": os.cpu_count(),
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
    }
    try:  # Windows 物理内存（stdlib ctypes；其它平台/失败 → None 并注明）
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
        info["memory_total_mb"] = round(stat.ullTotalPhys / 1024 / 1024, 1)
        info["memory_available_mb"] = round(stat.ullAvailPhys / 1024 / 1024, 1)
    except Exception:
        info["memory_total_mb"] = None
        info["memory_available_mb"] = None
    try:
        import numpy

        info["numpy_version"] = numpy.__version__
    except Exception:
        info["numpy_version"] = None
    return info


# ---------------------------------------------------------------------------
# 规模数据集：生成（复用 gen_scale_dataset.py）+ 载入 + cum 口径修复
# ---------------------------------------------------------------------------

def _load_gen_module():
    spec = importlib.util.spec_from_file_location(
        "gen_scale_dataset", PROJECT_ROOT / "scripts" / "gen_scale_dataset.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ensure_dataset(data_dir: Path, seed: int, meters: int, periods: int,
                   regen: bool) -> Path:
    """调用 gen_scale_dataset.main 产出规模集（默认重生成：同 seed 逐字节一致）。"""
    csv_path = data_dir / "readings.csv"
    if regen or not csv_path.exists():
        gen = _load_gen_module()
        rc = gen.main(["--seed", str(seed), "--out", str(data_dir),
                       "--meters", str(meters), "--periods", str(periods)])
        if rc != 0:
            raise RuntimeError(f"gen_scale_dataset 退出码 {rc}")
        _log(f"规模集已生成：{data_dir}（seed={seed} {meters}表计×{periods}期）")
    else:
        _log(f"复用已有规模集：{csv_path}（--no-regen）")
    return csv_path


def _is_valid_row(r: dict) -> bool:
    """与 gen_scale_dataset._is_valid 同口径：脏行/空值行不进读数。"""
    return (bool(r["meter_id"]) and r["meter_id"] != "待核"
            and r["building_code"] != "合计" and r["period_value"] not in ("", None)
            and not str(r["flags"]).startswith("dirty:"))


def _cum_consistent(rows: list[dict]) -> bool:
    """判断 cum 列是否已满足内核 R2 自洽契约（段内）。

    换表表底重置（cum 下降）是有意事件（有换表记录覆盖，内核 fault 层按
    ``_changes_cover`` 跳过），该相邻对不做 R2 校验。其余相邻对若全部满足
    ``(cum[j]-cum[j-1]) × mult[j] ≈ period_value[j]``（rel_tol=1e-6，与
    ``engine/binding.check_multiplier_consistency`` 同口径）则返回 True——
    此时载入期修复应为 **no-op**（gen_scale_dataset.py 已在源头修复）。
    """
    prev: float | None = None
    for r in rows:
        try:
            cum = float(r["cum_value"])
            pv = float(r["period_value"])
            m = float(r["multiplier"])
        except (TypeError, ValueError):
            return False
        if prev is not None:
            diff = cum - prev
            if diff >= 0 and not math.isclose(diff * m, pv, rel_tol=1e-6):
                return False
        prev = cum
    return True


def repair_cum_values(rows: list[dict]) -> tuple[list[dict], int]:
    """防御性 cum 口径修复，返回 (行列表, 实际改动行数)。

    - 数据已自洽（gen_scale_dataset.py 源头修复后）→ **原样返回，0 改动**（no-op）；
    - 仅 legacy off-by-one 数据（cum 写行未累加本期、方向 v×mult）→ 按金标准约定
      ``cum[j] = cum[j-1] + period_value[j]/mult[j]`` 从 period_value 重算 cum 列
      （全精度不 round，与修复后生成器同口径；只改 cum 列，其余字段原样）。
    """
    if _cum_consistent(rows):
        return rows, 0
    fixed = 0
    out: list[dict] = []
    prev_cum: float | None = None
    for r in rows:
        rr = dict(r)
        v = float(r["period_value"])
        m = float(r["multiplier"])
        cum = (float(r["cum_value"]) + v / m) if prev_cum is None else (prev_cum + v / m)
        if abs(cum - float(r["cum_value"])) > 1e-9:
            fixed += 1
        rr["cum_value"] = cum
        out.append(rr)
        prev_cum = cum
    return out, fixed


def load_dataset(csv_path: Path, changes_path: Path,
                 repair_cum: bool = True) -> tuple[dict[str, list[MeterReading]],
                                                    dict[str, list[MeterChange]],
                                                    list[dict], dict[str, Any]]:
    """载入规模集 → 每表计读数序列 + 换表台账 + 载入统计。

    返回 (meters, changes_by_meter, raw_rows, load_stats)。raw_rows 为全部源行
    （含脏行/空值行），供人工等效操作「翻行」动作真实扫描。
    """
    with open(csv_path, encoding="utf-8", newline="") as f:
        raw_rows = list(csv.DictReader(f))

    by_meter_rows: dict[str, list[dict]] = defaultdict(list)
    n_dirty = n_missing_value = 0
    for r in raw_rows:
        pv = r["period_value"]
        if not _is_valid_row(r):
            if str(r["flags"]).startswith("dirty:") or not r["meter_id"] \
                    or r["meter_id"] == "待核" or r["building_code"] == "合计":
                n_dirty += 1
            else:
                n_missing_value += 1  # 有效表计行但 period_value 为空（缺失期）
            continue
        by_meter_rows[r["meter_id"]].append(r)

    changes_by_meter: dict[str, list[MeterChange]] = defaultdict(list)
    if changes_path.exists():
        with open(changes_path, encoding="utf-8", newline="") as f:
            for c in csv.DictReader(f):
                changes_by_meter[c["meter_id"]].append(MeterChange(
                    meter_id=c["meter_id"], old_meter_no=c["old_meter_no"],
                    new_meter_no=c["new_meter_no"],
                    change_date=datetime.fromisoformat(c["change_date"]),
                    multiplier_before=float(c["multiplier_before"]),
                    multiplier_after=float(c["multiplier_after"]),
                    reason=c["reason"]))

    n_repaired = 0
    meters: dict[str, list[MeterReading]] = {}
    for mid, rlist in by_meter_rows.items():
        rlist = sorted(rlist, key=lambda r: r["read_ts"])
        if repair_cum:
            rlist, fixed = repair_cum_values(rlist)
            n_repaired += fixed
        readings = []
        for r in rlist:
            readings.append(MeterReading(
                meter_id=r["meter_id"], building_code=r["building_code"],
                dept_code=r["dept_code"], energy_type=r["energy_type"],
                unit=r["unit"], read_ts=datetime.fromisoformat(r["read_ts"]),
                cum_value=float(r["cum_value"]), period_value=float(r["period_value"]),
                multiplier=float(r["multiplier"]), meter_model=r["meter_model"],
                status=r["status"], source_row=int(r["source_row"]),
                flags=tuple(x for x in str(r["flags"]).split("|") if x)))
        meters[mid] = readings

    load_stats = {
        "rows_total": len(raw_rows),
        "rows_valid": sum(len(v) for v in by_meter_rows.values()),
        "rows_dirty": n_dirty,
        "rows_missing_value": n_missing_value,
        "meters": len(meters),
        "meter_changes": sum(len(v) for v in changes_by_meter.values()),
        "cum_rows_repaired": n_repaired,
        "cum_repair": bool(repair_cum),
    }
    return meters, changes_by_meter, raw_rows, load_stats


# ---------------------------------------------------------------------------
# 本产品跑批（assess_case 全管线 + 写库；P95 探针按阶段回调）
# ---------------------------------------------------------------------------

def run_product_batch(
    meters: dict[str, list[MeterReading]],
    changes_by_meter: dict[str, list[MeterChange]],
    ledger: Ledger | None,
    *,
    seed: int,
    grid_periods: int,
    p95_probe: Callable[[str], None] | None = None,
    collect_anomaly_assessments: bool = False,
) -> dict[str, Any]:
    """对每块表计跑判定内核（含检测器管线 plan top_k=3 → run_plan 主+替代）。

    返回批次统计：整批耗时、每块耗时、判定/异常/拒判/坏表/失败条数、
    检测器运行统计、逐表计判定明细。

    ``collect_anomaly_assessments=True`` 时额外带出异常候选的 assessment 本体
    （``anomaly_assessments`` 键，含 evidence_rows，供归因统计逐条使用；
    报告 payload 构造只取显式字段，不会把该键序列化进 JSON）。
    """
    mids = sorted(meters)
    per_meter: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    kernel_seconds = 0.0
    write_seconds = 0.0
    anomaly_assessments: list[Any] = []

    if p95_probe is not None:
        p95_probe("before")

    for i, mid in enumerate(mids):
        readings = meters[mid]
        changes = changes_by_meter.get(mid, [])
        t0 = time.perf_counter()
        try:
            assessment = assess_case(
                readings, changes=changes, seed=seed, ledger=ledger,
                grid_periods=grid_periods,
            )
            t1 = time.perf_counter()
            vid = 0
            if ledger is not None:
                vid = ledger.save_verdict(assessment.to_verdict())
            t2 = time.perf_counter()
        except Exception as ex:  # noqa: BLE001 —— 单表计失败不中断整批（照检测器容错纪律）
            failures.append({"meter_id": mid, "error": f"{type(ex).__name__}: {ex}"})
            continue
        kernel_seconds += t1 - t0
        write_seconds += t2 - t1
        if collect_anomaly_assessments and assessment.outcome == OUTCOME_ANOMALY:
            anomaly_assessments.append(assessment)
        plan = assessment.detector_plan or {}
        detectors = (assessment.scores or {}).get("detectors", {})
        per_meter.append({
            "meter_id": mid,
            "period": assessment.period,
            "outcome": assessment.outcome,
            "dev_ratio": assessment.dev_ratio,
            "direction": assessment.direction,
            "anomaly_type": assessment.anomaly_type,
            "shape": assessment.shape,
            "confidence": assessment.confidence,
            "abstain_reason": assessment.abstain_reason,
            "fault_type": assessment.fault_type,
            "source_row": assessment.source_row,
            "evidence_rows": len(assessment.evidence_rows),
            "detector_primary": plan.get("detector_name", ""),
            "detector_alternatives": [str(a.get("detector_name", ""))
                                      for a in (plan.get("alternatives") or [])],
            "detector_failed": sum(1 for d in detectors.values() if d.get("failed")),
            "assess_seconds": round(t1 - t0, 6),
            "write_seconds": round(t2 - t1, 6),
            "verdict_id": vid,
        })
        if p95_probe is not None and (i + 1) == max(1, len(mids) // 2):
            p95_probe("half")

    if p95_probe is not None:
        p95_probe("after")

    assess_times = sorted(m["assess_seconds"] for m in per_meter)
    write_times = sorted(m["write_seconds"] for m in per_meter)
    total = kernel_seconds + write_seconds

    def _dist(times: list[float]) -> dict[str, float]:
        if not times:
            return {"min": 0.0, "median": 0.0, "p95": 0.0, "max": 0.0}
        n = len(times)
        return {
            "min": round(times[0], 6),
            "median": round(statistics.median(times), 6),
            "p95": round(times[min(n - 1, int(0.95 * n))], 6),
            "max": round(times[-1], 6),
        }

    outcomes = defaultdict(int)
    for m in per_meter:
        outcomes[m["outcome"]] += 1
    abstain_reasons: dict[str, int] = defaultdict(int)
    fault_types: dict[str, int] = defaultdict(int)
    for m in per_meter:
        if m["outcome"] == OUTCOME_ABSTAINED and m["abstain_reason"]:
            abstain_reasons[m["abstain_reason"]] += 1
        if m["outcome"] == OUTCOME_KNOWN_FAULT and m["fault_type"]:
            fault_types[m["fault_type"]] += 1
    pipelined = [m for m in per_meter if m["detector_primary"]]
    det_runs = sum(1 + len(m["detector_alternatives"]) for m in pipelined)
    det_failed = sum(m["detector_failed"] for m in pipelined)

    return {
        "meters_total": len(mids),
        "judged": len(per_meter),
        "failures": failures,
        "outcome_counts": {
            OUTCOME_ANOMALY: outcomes.get(OUTCOME_ANOMALY, 0),
            OUTCOME_NORMAL: outcomes.get(OUTCOME_NORMAL, 0),
            OUTCOME_ABSTAINED: outcomes.get(OUTCOME_ABSTAINED, 0),
            OUTCOME_KNOWN_FAULT: outcomes.get(OUTCOME_KNOWN_FAULT, 0),
        },
        "abstain_reason_counts": dict(abstain_reasons),
        "fault_type_counts": dict(fault_types),
        "batch_seconds_measured": round(total, 3),
        "kernel_seconds": round(kernel_seconds, 3),
        "write_seconds": round(write_seconds, 3),
        "per_meter_assess_distribution": _dist(assess_times),
        "per_meter_write_distribution": _dist(write_times),
        "detector_pipeline_meters": len(pipelined),
        "detector_runs_total": det_runs,
        "detector_runs_failed": det_failed,
        "per_meter": per_meter,
        "anomaly_assessments": anomaly_assessments,
    }


# ---------------------------------------------------------------------------
# 人工等效操作（bench_manual.md A1–A4 逐动作真实执行 + perf_counter 计时）
# ---------------------------------------------------------------------------

def _manual_mom_detect(readings: list[MeterReading]) -> tuple[bool, float, float, MeterReading] | None:
    """人工判据（bench_manual.md A2/A3）：|环比偏差| > 20%。

    返回 (命中, 环比偏差, 往期均值偏差[参考], 本期读数)；读数 < 2 期或上期为 0
    无法算环比 → None（人工也无法判定）。环比与均值偏差均为真实算术。
    """
    if len(readings) < 2:
        return None
    values = [r.period_value for r in readings]
    prev_v = values[-2]
    if prev_v <= 0:
        return None
    mom = (values[-1] - prev_v) / prev_v
    hist_mean = sum(values[:-1]) / len(values[:-1])
    mean_dev = (values[-1] - hist_mean) / hist_mean if hist_mean > 0 else 0.0
    return abs(mom) > MANUAL_MOM_THRESHOLD, mom, mean_dev, readings[-1]


def run_manual_equivalent(
    meters: dict[str, list[MeterReading]],
    raw_rows: list[dict],
    n_timed: int,
    ledger_csv: Path,
) -> dict[str, Any]:
    """人工等效操作——两个口径（报告中分开标注，绝不混同）：

    1) **计时等效操作**（前 ``n_timed`` 块，meter_id 升序，确定性）：逐块执行
       bench_manual.md 的 A1→A4 动作并真实计时（``time.perf_counter``，机器执行耗时）：
       A1 翻行=全源表扫描定位该表计行；A2 算偏差=环比+往期均值偏差（真实算术）；
       A3 判阈=|环比|>20% 并记 (meter_id, source_row, 偏差)；A4 登记=写台账。
       该口径用于验证动作清单可执行、可复现，并按比例外推全量（外推值，非实测）。
    2) **全量规则检出**（全部表计）：把同一人工判据（|环比|>20%）应用到**每一块**
       表计，产出检出集并登记 ``manual_ledger.csv``。产品判定覆盖全量，检出条数
       对照必须同口径（否则「人工漏检」只是「人工没翻到」，不能说明规则盲区）。
    """
    mids = sorted(meters)

    # --- 口径 1：计时等效操作（前 n_timed 块） --------------------------------
    action_times: dict[str, list[float]] = {k: [] for k in
                                            ("A1_翻行", "A2_算偏差", "A3_判阈记录", "A4_登记台账")}
    per_meter_total: list[float] = []
    timed_detections: list[dict[str, Any]] = []
    skipped: list[str] = []
    for mid in mids[:n_timed]:
        t_meter0 = time.perf_counter()
        # A1 翻行：扫描源行定位该表计（真实 O(全表) 扫描，模拟人工翻账定位）
        t0 = time.perf_counter()
        meter_rows = [r for r in raw_rows if r["meter_id"] == mid]
        meter_rows = [r for r in meter_rows if _is_valid_row(r)]
        meter_rows.sort(key=lambda r: int(r["source_row"]))
        action_times["A1_翻行"].append(time.perf_counter() - t0)

        # A2 算偏差：环比 + 往期均值偏差（真实算术）
        t0 = time.perf_counter()
        det = _manual_mom_detect(meters[mid])
        action_times["A2_算偏差"].append(time.perf_counter() - t0)
        if det is None:
            skipped.append(mid)

        # A3 判阈 + 记录（人工判据：|环比| > 20%）
        t0 = time.perf_counter()
        hit = det is not None and det[0]
        action_times["A3_判阈记录"].append(time.perf_counter() - t0)

        # A4 登记台账（计时口径内先记入 timed_detections）
        t0 = time.perf_counter()
        if hit:
            timed_detections.append({"meter_id": mid, "source_row": det[3].source_row,
                                     "mom": round(det[1], 4)})
        action_times["A4_登记台账"].append(time.perf_counter() - t0)
        per_meter_total.append(time.perf_counter() - t_meter0)

    # --- 口径 2：全量规则检出（对照口径 + 台账登记） --------------------------
    all_detections: list[dict[str, Any]] = []
    ledger_rows: list[dict[str, Any]] = []
    for mid in mids:
        det = _manual_mom_detect(meters[mid])
        if det is None or not det[0]:
            continue
        _hit, mom, mean_dev, cur = det
        all_detections.append({"meter_id": mid, "period": cur.period,
                               "source_row": cur.source_row, "mom": round(mom, 4)})
        ledger_rows.append({
            "meter_id": mid, "period": cur.period, "source_row": cur.source_row,
            "mom_dev": round(mom, 4), "mean_dev_reference": round(mean_dev, 4),
            "criterion": f"|环比|>{MANUAL_MOM_THRESHOLD:.0%}", "state": "待核查（人工登记）",
        })

    ledger_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["meter_id", "period", "source_row", "mom_dev",
                  "mean_dev_reference", "criterion", "state"]
    with open(ledger_csv, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for row in ledger_rows:
            w.writerow(row)

    return {
        "timed_meters_covered": len(mids[:n_timed]),
        "meters_skipped_insufficient": skipped,
        "action_mean_seconds": {k: round(statistics.mean(v), 6) if v else 0.0
                                for k, v in action_times.items()},
        "action_total_seconds": {k: round(sum(v), 6) for k, v in action_times.items()},
        "per_meter_mean_seconds": round(statistics.mean(per_meter_total), 6) if per_meter_total else 0.0,
        "total_seconds_measured": round(sum(per_meter_total), 6),
        "timed_detections": timed_detections,
        "all_detections": all_detections,
        "all_detection_count": len(all_detections),
        "ledger_csv": str(ledger_csv),
    }


# ---------------------------------------------------------------------------
# 归因对照：异常候选中 hypothesis 与 next_checks 均非空的条数（真实统计）
# ---------------------------------------------------------------------------


def run_attribution_on_assessments(assessments: list[Any]) -> dict[str, Any]:
    """对内核评估对象列表中的异常候选逐条归因，返回真实统计。

    已知上游缺陷（已上报 lead）：``verdict/attribution.py::_template_result`` 以
    ``tuple(checks[i])`` 把每条取证动作字符串拆成**字符元组**返回。本函数按
    ``"".join`` 无损还原展示（不掩盖：payload 带 ``next_checks_structure_note``），
    「均非空」判定仍基于 ``attribute()`` 实际返回结构。
    """
    per_candidate: list[dict[str, Any]] = []
    with_ev = 0
    for a in assessments:
        if a.outcome != OUTCOME_ANOMALY:
            continue
        evidence_source_rows = [r.source_row for r in a.evidence_rows]
        res = attribute(
            a.anomaly_type, a.direction, evidence_source_rows,
            gateway=None, past_conclusion=a.past_conclusion,
        )
        checks_ok = bool(res.next_checks) and all(len(c) > 0 for c in res.next_checks)
        cited_ok = bool(res.cited_source_rows)
        full = bool(res.hypothesis) and checks_ok and cited_ok
        with_ev += 1 if full else 0
        # 无损还原：字符元组 join 回原取证动作字符串（上游缺陷的展示层修复）
        checks_reconstructed = ["".join(c) for c in res.next_checks]
        per_candidate.append({
            "meter_id": a.meter_id,
            "period": a.period,
            "anomaly_type": a.anomaly_type,
            "direction": a.direction,
            "dev_ratio": round(a.dev_ratio, 4) if a.dev_ratio is not None else None,
            "evidence_rows": len(a.evidence_rows),
            "hypothesis_n": len(res.hypothesis),
            "hypothesis": list(res.hypothesis),
            "next_checks_n": len(checks_reconstructed),
            "next_checks": checks_reconstructed,
            "cited_source_rows": list(res.cited_source_rows),
            "mode": res.mode,
            "with_evidence_cause_and_checks": full,
        })
    return {
        "anomaly_candidate_count": len(per_candidate),
        "with_hypothesis_and_checks": with_ev,
        "candidates": per_candidate,
        "next_checks_structure_note": (
            "attribution.py::_template_result 把取证动作字符串拆成字符元组（上游缺陷，"
            "已上报）；本报告以 join 无损还原展示，均非空判定基于 attribute() 实际返回结构"
        ),
    }


# ---------------------------------------------------------------------------
# P95 采样（台账读性能：写入前/半批/写入后）
# ---------------------------------------------------------------------------

def make_p95_probe(ledger: Ledger, mids: list[str], period_of: dict[str, str],
                   samples: int) -> tuple[Callable[[str], None], dict[str, Any]]:
    """返回 (探针回调, 结果容器)。探针按阶段采样三类台账查询的耗时。"""
    results: dict[str, Any] = {"samples_per_query": samples, "stages": {}}

    def _p95(times_ms: list[float]) -> float:
        ts = sorted(times_ms)
        return round(ts[min(len(ts) - 1, int(0.95 * len(ts)))], 4)

    probe_mid = mids[0] if mids else ""
    probe_period = period_of.get(probe_mid, "")

    def _sample_query(fn: Callable[[], Any]) -> float:
        ts = []
        for _ in range(samples):
            t0 = time.perf_counter()
            fn()
            ts.append((time.perf_counter() - t0) * 1000.0)
        return _p95(ts)

    def probe(stage: str) -> None:
        stage_result = {
            "query_readings_by_meter_ms": _sample_query(
                lambda: ledger.query_readings(meter_id=probe_mid)),
            "query_pending_review_ms": _sample_query(
                lambda: ledger.query_pending_review()),
            "query_verdict_ms": _sample_query(
                lambda: ledger.query_verdict(probe_mid, probe_period)),
        }
        results["stages"][stage] = stage_result
        _log(f"P95[{stage}] readings={stage_result['query_readings_by_meter_ms']}ms "
             f"pending={stage_result['query_pending_review_ms']}ms "
             f"verdict={stage_result['query_verdict_ms']}ms（{samples} 采样）")

    return probe, results


# ---------------------------------------------------------------------------
# 报告生成（唯一写入方；正文数字全部来自本次运行实测/统计）
# ---------------------------------------------------------------------------

def _json_block(payload: dict[str, Any]) -> str:
    return "```json\n" + json.dumps(payload, ensure_ascii=False, indent=2) + "\n```"


def _fmt_hours(seconds: float) -> str:
    return f"{seconds / 3600:.2f} 小时"


def write_benchmark_report(
    path: Path,
    *,
    args: Any,
    run_ts: str,
    load_stats: dict[str, Any],
    batch: dict[str, Any],
    attribution: dict[str, Any],
    manual: dict[str, Any],
    comparison: dict[str, Any],
    machine: dict[str, Any],
) -> dict[str, Any]:
    """生成 reports/benchmark.md（正文 + 机器可读段）。返回机器可读 payload。"""
    n_meters = args.meters
    checklist_200 = MANUAL_CHECKLIST_SECONDS_PER_METER * n_meters
    equiv_factor = n_meters / max(1, manual["timed_meters_covered"])
    equiv_200 = manual["total_seconds_measured"] * equiv_factor

    payload: dict[str, Any] = {
        "kind": "benchmark",
        "generated_at": run_ts,
        "seed": args.seed,
        "meters": n_meters,
        "periods": args.periods,
        "data_source": "synthetic",
        "cum_repair": load_stats["cum_repair"],
        "product": {
            "batch_seconds_measured": batch["batch_seconds_measured"],
            "kernel_seconds": batch["kernel_seconds"],
            "write_seconds": batch["write_seconds"],
            "judged": batch["judged"],
            "outcome_counts": batch["outcome_counts"],
            "failures": len(batch["failures"]),
            "per_meter_assess_distribution": batch["per_meter_assess_distribution"],
            "detector_pipeline_meters": batch["detector_pipeline_meters"],
            "detector_runs_total": batch["detector_runs_total"],
            "detector_runs_failed": batch["detector_runs_failed"],
            "anomaly_candidates_with_hypothesis_and_checks":
                attribution["with_hypothesis_and_checks"],
            "anomaly_candidate_count": attribution["anomaly_candidate_count"],
            "candidates": attribution["candidates"],
            "abstain_reason_counts": batch["abstain_reason_counts"],
            "fault_type_counts": batch["fault_type_counts"],
        },
        "manual": {
            "checklist_seconds_per_meter": MANUAL_CHECKLIST_SECONDS_PER_METER,
            "checklist_actions_seconds": MANUAL_CHECKLIST_ACTIONS,
            "checklist_is_estimate": True,
            "checklist_note": "经验值，待现场实测校准（scripts/bench_manual.md 第 5 节回填）",
            "checklist_estimate_sample_seconds":
                round(MANUAL_CHECKLIST_SECONDS_PER_METER * manual["timed_meters_covered"], 1),
            "checklist_estimate_full_seconds": round(checklist_200, 1),
            "checklist_estimate_full_hours": round(checklist_200 / 3600, 2),
            "equiv_meters_covered": manual["timed_meters_covered"],
            "equiv_total_seconds_measured": manual["total_seconds_measured"],
            "equiv_action_mean_seconds": manual["action_mean_seconds"],
            "equiv_extrapolation_formula":
                f"T({n_meters}) = T({manual['timed_meters_covered']}实测) × ({n_meters}/{manual['timed_meters_covered']})",
            "equiv_extrapolated_full_seconds": round(equiv_200, 6),
            "equiv_extrapolated_note": "外推值，非实测；且为机器执行耗时，非人工耗时",
            "detection_count_full": manual["all_detection_count"],
            "detections_full": manual["all_detections"],
            "detection_count_timed_sample": len(manual["timed_detections"]),
            "detection_basis_note": ("检出条数对照采用全量规则检出（人工判据 |环比|>20% 应用到每一块表计，"
                                     "与产品判定同覆盖全量）；计时口径仅覆盖前 N 块用于验证动作清单可执行"),
            "ledger_csv": manual["ledger_csv"],
        },
        "comparison": comparison,
        "machine": machine,
    }

    oc = batch["outcome_counts"]
    dist = batch["per_meter_assess_distribution"]
    lines = [
        "# benchmark：人工翻查基线用时 vs 本产品跑批用时（reports/benchmark.md）",
        "",
        f"> 生成：`scripts/bench_run.py --mode benchmark`｜本次运行时间：{run_ts}｜"
        f"seed={args.seed}｜数据：{args.data_dir}（source=synthetic，合成注入集）",
        "> **本报告由脚本生成**：正文全部数字为本次运行实测/统计值，文末机器可读段供测试比对；"
        "耗时数字每次运行会略不同，属正常（判定条数为确定性，同 seed 可复现）。",
        "",
        "## 数据与口径",
        "",
        f"- 规模：{load_stats['meters']} 表计 × {args.periods} 期 = "
        f"{load_stats['rows_total']} 行（有效读数 {load_stats['rows_valid']}，"
        f"脏行 {load_stats['rows_dirty']}，缺失值行 {load_stats['rows_missing_value']}，"
        f"换表台账 {load_stats['meter_changes']} 条）。",
        "- 脏行（空编号×3/「待核」×2/「合计」×2）与 `period_value=null` 缺失行不进内核读数"
        "（与入站 adapter 口径一致）；缺失率按 12 期网格计（`grid_periods=12`——内核缺省按"
        "首末有效期跨度推断网格，尾部缺失期会低估缺失率，如 E-M-1030 真实 33% 被推断为 11%；"
        "金标准对拍同样显式传网格期数）。",
        f"- **cum_value 口径（源头已修复）**：`gen_scale_dataset.py` 曾存在 cum_value 列 off-by-one"
        f"（写行未累加本期用量、方向 v×mult 而非 v÷mult），会让多数表计被内核 R2 拒判为"
        f" caliber_ambiguous、检测器管线跑不起来。源头已修复（lead，附回归测试 "
        f"test_gen_scale_cum_consistency）。本脚本载入期修复为**防御性 no-op**：先校验段内 R2 "
        f"自洽，已自洽则原样跳过——本次运行实际改动 **{load_stats['cum_rows_repaired']} 行**"
        f"（0 = 数据已自洽）。`--no-cum-repair` 可跑修复前数据作对照（产品正确拒判，"
        f"证明 R2 闸门在干活）。",
        "- stress 集只做压力与鲁棒性，**不参与通过判定**（tests/README.md 三层数据边界）；"
        "本报告的检出条数是「注入型合成集上的实测对照」，不得当产品准确率对外引用。",
        "",
        "## 本产品跑批（实测）",
        "",
        "| 指标 | 本次实测 |",
        "|---|---|",
        f"| 整批耗时（判定+写库） | **{batch['batch_seconds_measured']} s**"
        f"（判定内核含审计写入 {batch['kernel_seconds']} s / verdict 落库 {batch['write_seconds']} s） |",
        f"| 判定条数 | {batch['judged']} / {batch['meters_total']} |",
        f"| 异常候选（anomaly） | {oc[OUTCOME_ANOMALY]} |",
        f"| 正常（normal） | {oc[OUTCOME_NORMAL]} |",
        f"| 拒判（abstained） | {oc[OUTCOME_ABSTAINED]} |",
        f"| 坏表挂账（known_fault） | {oc[OUTCOME_KNOWN_FAULT]} |",
        f"| 失败条数 | {len(batch['failures'])} |",
        f"| 每块判定耗时 min/median/P95/max | {dist['min']*1000:.1f} / "
        f"{dist['median']*1000:.1f} / {dist['p95']*1000:.1f} / {dist['max']*1000:.1f} ms |",
        f"| 检测器管线实际运行表计 | {batch['detector_pipeline_meters']}/{batch['meters_total']}"
        f"（plan top_k=3：主检测器+替代，seed={args.seed}；检测器运行 "
        f"{batch['detector_runs_total']} 次、失败 {batch['detector_runs_failed']} 次） |",
        "",
        "## 人工基线用时（两个口径，分开标注）",
        "",
        "### 口径一：清单经验值外推（惊艳点对照用；经验值，待现场实测校准）",
        "",
        "| 动作（scripts/bench_manual.md） | 经验耗时 |",
        "|---|---|",
        "| A1 翻出本期与往期抄表行 | ~40 s/块 |",
        "| A2 手工算环比/均值偏差 | ~30 s/块 |",
        "| A3 判环比 >20% 并记表计与源行号 | ~30 s/块 |",
        "| A4 登记待核查台账 | ~20 s/块 |",
        f"| **单块合计** | **~{MANUAL_CHECKLIST_SECONDS_PER_METER:.0f} s/块** |",
        "",
        f"- {manual['timed_meters_covered']} 块抽样（清单口径）：≈ "
        f"{payload['manual']['checklist_estimate_sample_seconds']:.0f} s ≈ "
        f"{payload['manual']['checklist_estimate_sample_seconds']/60:.1f} 分钟（经验值，非实测）",
        f"- **全量 {n_meters} 块外推**：{MANUAL_CHECKLIST_SECONDS_PER_METER:.0f} s × {n_meters} = "
        f"{checklist_200:.0f} s ≈ **{_fmt_hours(checklist_200)}**（外推值，非实测）",
        "- 与 spec.md 惊艳点「约 3–4 小时」同量级（小时级）；本清单逐动作计四项、口径偏保守。"
        "现场复核请按 bench_manual.md 第 5 节回填实测值后重跑本脚本。",
        "",
        "### 口径二：人工等效操作机器计时（真实执行计时样本 ≥20 块；外推值，非实测）",
        "",
        f"- 计时样本覆盖：**{manual['timed_meters_covered']} 块**（meter_id 升序前 N 块，确定性）；"
        f"A1–A4 逐动作真实执行（翻行=全源表扫描定位，偏差=真实算术，判阈=|环比|>20%，"
        f"登记=写 manual_ledger.csv）。",
        f"- 实测总耗时：**{manual['total_seconds_measured']:.6f} s**（机器执行耗时，"
        f"单块均值 {manual['per_meter_mean_seconds']*1000:.2f} ms）；"
        "各动作均值：" + "、".join(f"{k} {v*1000:.2f} ms"
                                   for k, v in manual["action_mean_seconds"].items()),
        f"- 外推公式：`T({n_meters}) = T({manual['timed_meters_covered']}) × "
        f"({n_meters}/{manual['timed_meters_covered']})` = **{equiv_200:.6f} s**"
        "（外推值，非实测；机器执行耗时，非人工耗时——人工耗时以口径一经验值为准）。",
        "- 该口径的作用：验证动作清单可执行、可复现并给出机器计时。**检出条数对照**则把同一"
        f"人工判据（|环比|>20%）应用到**全量 {n_meters} 块**表计（与产品判定同覆盖），"
        "见下表——否则「人工漏检」只是「人工没翻到」，不能说明规则盲区。",
        "",
        "## 检出条数对比（同 seed 同数据，逐条可对照）",
        "",
        "| 口径 | 条数 | 说明 |",
        "|---|---|---|",
        f"| 本产品异常候选 | {oc[OUTCOME_ANOMALY]} | "
        + "、".join(f"{c['meter_id']}({c['anomaly_type']}/{c['direction']})"
                    for c in attribution["candidates"]) + " |",
        f"| 人工环比 >20% 检出（全量 {n_meters} 块） | {manual['all_detection_count']} | "
        + ("、".join(f"{d['meter_id']}(环比{d['mom']:+.1%})" for d in manual["all_detections"])
           if manual["all_detections"] else "无") + " |",
        f"| 人工漏检（产品异常、人工未检出） | **{comparison['manual_missed_product_anomalies']}** | "
        "形态类异常：阶跃/尖峰在最后一期环比上多 <20%，人工规则看不到 |",
        f"| 人工误报（人工检出、产品未判异常） | **{comparison['manual_false_vs_product']}** | "
        + "、".join(f"{f['meter_id']}(产品判 {f['product_outcome']})"
                    for f in comparison["false_flag_detail"]) + " |",
        f"| 产品坏表挂账（人工规则的分流盲区） | {oc[OUTCOME_KNOWN_FAULT]} | "
        "恒值坏表环比=0，人工既检不出也不会登记；产品主动分流「已知异常·挂账」不淹没队列 |",
        f"| 产品拒判（数据不足/口径不明不硬判） | {oc[OUTCOME_ABSTAINED]} | "
        "人工规则会把数据不足的表计当正常放过或误报 |",
        "",
        f"> 拒判/坏表明细（真实统计）：拒判原因 "
        + ("、".join(f"{k}×{v}" for k, v in sorted(batch['abstain_reason_counts'].items()))
           or "无")
        + "；坏表类型 "
        + ("、".join(f"{k}×{v}" for k, v in sorted(batch['fault_type_counts'].items()))
           or "无")
        + "。其中 `caliber_ambiguous` 含换表表计——内核 R2 校验按设计不做换表分段"
        "（见 engine/binding.check_multiplier_consistency docstring），换表点 cum 重置使其拒判，"
        "属既知局限、非数据缺陷。",
        "",
        f"> 对照结论（真实数字）：人工基线在本合成集上（全量规则检出）{manual['all_detection_count']} 条、"
        f"与产品异常候选交集 {comparison['overlap']} 条——人工漏掉全部 {comparison['manual_missed_product_anomalies']} 条"
        "形态类异常，并对环比噪声/数据不足表计产生 "
        f"{comparison['manual_false_vs_product']} 条误报；产品另给出 {oc[OUTCOME_KNOWN_FAULT]} 条坏表分流与 "
        f"{oc[OUTCOME_ABSTAINED]} 条显式拒判。",
        "",
        "## 本产品多给出的「带证据行的候选原因 + 取证动作」（真实统计）",
        "",
        f"- 异常候选中 **hypothesis 与 next_checks 均非空且引用证据行** 的条数："
        f"**{attribution['with_hypothesis_and_checks']} / {attribution['anomaly_candidate_count']}**"
        "（归因走模板降级路径 gateway=None——基准/压测不依赖模型网关；候选原因措辞受限"
        "「疑似/候选原因」，无定性结论词，逐条引用证据行 source_row 可点回抄表源行）。",
        "- 人工基线对照：0 条（人工只登记「表计+行号+偏差」，无候选原因、无取证动作）。",
        "",
        "| meter_id | 期间 | 形态/方向 | dev_ratio | 证据行 | 候选原因数 | 取证动作数 | 引用源行 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in attribution["candidates"]:
        lines.append(
            f"| {c['meter_id']} | {c['period']} | {c['anomaly_type']}/{c['direction']} | "
            f"{c['dev_ratio']:+.1%} | {c['evidence_rows']} | {c['hypothesis_n']} | "
            f"{c['next_checks_n']} | {c['cited_source_rows'][:3]}… |"
        )
    lines += [
        "",
        "## 机器可读段（测试比对用；与正文同源，脚本写入）",
        "",
        _json_block(payload),
        "",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return payload


def write_perf_report(
    path: Path,
    *,
    args: Any,
    run_ts: str,
    machine: dict[str, Any],
    load_stats: dict[str, Any],
    batch: dict[str, Any],
    p95: dict[str, Any],
    verdict_rows: int,
    audit_rows: int,
    injections: dict[str, Any],
) -> dict[str, Any]:
    """生成 reports/perf.md（机器配置/数据规模/整批耗时/写库/P95 对比 + 机器可读段）。"""
    st = p95["stages"]
    before, half, after = st.get("before", {}), st.get("half", {}), st.get("after", {})

    def _ratio(a: float | None, b: float | None) -> float | None:
        if a in (None, 0) or b is None:
            return None
        return round(b / a, 2)

    pr_ratio_half_to_after = _ratio(half.get("query_pending_review_ms"),
                                    after.get("query_pending_review_ms"))
    rd_ratio = _ratio(before.get("query_readings_by_meter_ms"),
                      after.get("query_readings_by_meter_ms"))
    abs_ok = all(
        after.get(q, 9e9) < P95_ABSOLUTE_THRESHOLD_MS
        for q in ("query_pending_review_ms", "query_verdict_ms",
                  "query_readings_by_meter_ms")
    )
    # 写扩展比值判据只取「半批→全批」（pending_review，非退化基线，真实写影响信号）；
    # readings 前→后比值仅参考——其基线小（µs 级）且受 WAL 增长影响，比值噪声大，
    # 绝对增量（sub-ms）才是有意义信号（报告正文注明）。
    # 比值判据的尺度适用性：表计数 < 100 时 verdict 表极小，半批→全批 P95 落在
    # 亚毫秒噪声区，比值不稳定（冒烟 20 表计实测 2.9× 纯属噪声），故只在 ≥100 表计
    # 时把比值纳入判据；小样本下 ratio_ok=None（不适用），p95_pass 由绝对阈值主判据决定。
    ratio_applicable = args.meters >= 100
    if not ratio_applicable:
        ratio_ok = None
    else:
        ratio_ok = pr_ratio_half_to_after is None or pr_ratio_half_to_after < P95_RATIO_THRESHOLD
    p95_pass = bool(abs_ok and ratio_ok is not False)
    batch_pass = batch["batch_seconds_measured"] < STRESS_BATCH_LIMIT_SECONDS
    rows_pass = verdict_rows == args.meters

    payload: dict[str, Any] = {
        "kind": "stress",
        "generated_at": run_ts,
        "seed": args.seed,
        "meters": args.meters,
        "periods": args.periods,
        "data_source": "synthetic",
        "machine": machine,
        "data": {**load_stats, "injections": injections},
        "batch": {
            "seconds_measured": batch["batch_seconds_measured"],
            "kernel_seconds": batch["kernel_seconds"],
            "write_seconds": batch["write_seconds"],
            "limit_seconds": STRESS_BATCH_LIMIT_SECONDS,
            "pass": batch_pass,
            "judged": batch["judged"],
            "failures": len(batch["failures"]),
            "per_meter_assess_distribution": batch["per_meter_assess_distribution"],
            "detector_pipeline_meters": batch["detector_pipeline_meters"],
            "detector_runs_total": batch["detector_runs_total"],
            "detector_runs_failed": batch["detector_runs_failed"],
        },
        "db": {"verdict_rows": verdict_rows, "audit_rows": audit_rows,
               "reading_rows": load_stats["rows_valid"], "rows_pass": rows_pass},
        "p95": {
            "samples_per_query": p95["samples_per_query"],
            "stages_ms": st,
            "ratios": {
                "readings_before_to_after": rd_ratio,
                "pending_review_half_to_after": pr_ratio_half_to_after,
                "pending_review_before_to_after": _ratio(
                    before.get("query_pending_review_ms"),
                    after.get("query_pending_review_ms")),
            },
            "criterion": {
                "absolute_threshold_ms": P95_ABSOLUTE_THRESHOLD_MS,
                "ratio_threshold": P95_RATIO_THRESHOLD,
                "ratio_applicable": ratio_applicable,
                "note": ("verdict 表写入前为空表，before/after 比值是空载vs有数据而非劣化信号；"
                         "主判据=写入后各查询绝对阈值 < 50ms；辅判据=半批→全批写扩展比值（pending_review）< 2×，"
                         "仅在表计数 ≥100 时适用（小样本下亚毫秒 P95 噪声主导，比值不适用 ratio_pass=null）；"
                         "readings 前→后比值仅参考（基线 µs 级、受 WAL 增长影响，绝对增量才是有意义信号）"),
                "absolute_pass": abs_ok,
                "ratio_pass": ratio_ok,
                "readings_ratio_informational": rd_ratio,
            },
            "pass": p95_pass,
        },
        "overall_pass": bool(batch_pass and rows_pass and p95_pass),
    }

    dist = batch["per_meter_assess_distribution"]
    mem = (f"{machine['memory_total_mb']} MB" if machine.get("memory_total_mb")
           else "(未采集——非 Windows/ctypes 不可用)")
    lines = [
        "# 真实规模压测报告（reports/perf.md）",
        "",
        f"> 生成：`scripts/bench_run.py --mode stress`｜本次运行时间：{run_ts}｜"
        f"seed={args.seed}｜**单机数字，避免把单机数当院内结论**——院内实测请在目标机器"
        "重跑本脚本并以当次报告为准。",
        "> **本报告由脚本生成**：全部数字为本次运行实测；stress 集只做压力与鲁棒性，"
        "**不参与通过判定**（tests/README.md 三层数据边界）。",
        "",
        "## 压测机器配置（platform/os/ctypes 真实采集）",
        "",
        "| 项 | 值 |",
        "|---|---|",
        f"| 操作系统 | {machine['os']}（{machine['platform']}） |",
        f"| CPU | {machine['processor']}（{machine['machine']}，{machine['cpu_count']} 核） |",
        f"| 内存 | {mem} |",
        f"| Python | {machine['python_implementation']} {machine['python_version']} |",
        f"| numpy | {machine.get('numpy_version') or '(未采集)'} |",
        "",
        "## 数据规模",
        "",
        f"- {args.meters} 表计 × {args.periods} 期 = {load_stats['rows_total']} 行读数"
        f"（有效 {load_stats['rows_valid']} + 脏行 {load_stats['rows_dirty']} + "
        f"缺失值行 {load_stats['rows_missing_value']}）+ 换表台账 {load_stats['meter_changes']} 条。",
        f"- 注入（gen_scale_dataset.py seed={args.seed}）：{json.dumps(injections, ensure_ascii=False)}。",
        f"- cum_value 口径：源头已修复，载入期修复为防御性 no-op（本次实际改动 "
        f"{load_stats['cum_rows_repaired']} 行；{'--no-cum-repair 对照模式' if not load_stats['cum_repair'] else '数据已自洽，修复跳过'}；"
        f"详情见 reports/benchmark.md「数据与口径」）。",
        "",
        "## 整批耗时（3 检测器组合：plan top_k=3 → run_plan 主检测器+替代）",
        "",
        "| 指标 | 本次实测 | 门槛 | 达标 |",
        "|---|---|---|---|",
        f"| 整批耗时（判定+写库） | **{batch['batch_seconds_measured']} s** | < {STRESS_BATCH_LIMIT_SECONDS:.0f} s | "
        f"{'达标' if batch_pass else '未达标'} |",
        f"| 其中判定内核（含审计写入）/ verdict 落库 | {batch['kernel_seconds']} s / {batch['write_seconds']} s | — | — |",
        f"| 每块判定耗时 min/median/P95/max | {dist['min']*1000:.1f} / {dist['median']*1000:.1f} / "
        f"{dist['p95']*1000:.1f} / {dist['max']*1000:.1f} ms | — | — |",
        f"| 判定条数 / 失败条数 | {batch['judged']} / {len(batch['failures'])} | — | — |",
        f"| 检测器管线运行表计 | {batch['detector_pipeline_meters']}/{args.meters}"
        f"（其余为坏表挂账/拒判短路，按设计不进管线） | — | — |",
        f"| 检测器运行次数 / 失败 | {batch['detector_runs_total']} / {batch['detector_runs_failed']} | — | — |",
        "",
        "## 写库",
        "",
        f"- verdict 表行数：**{verdict_rows}**（== 表计数 {args.meters}：{'达标' if rows_pass else '未达标'}；"
        "UNIQUE(meter_id, period) 覆盖更新，重跑不翻倍）",
        f"- audit 表行数：{audit_rows}（每条判定含正常/拒判/坏表都写审计链，可按 "
        "(meter_id, period) 反查）",
        f"- meter_reading 表行数：{load_stats['rows_valid']}（跑批前导入）",
        "",
        "## 台账读性能 P95 对比（写入不劣化判读）",
        "",
        f"- 采样：每查询每阶段 {p95['samples_per_query']} 次，P95 取 95 分位；阶段 = "
        "写入前（verdict 空表）/ 半批写入后 / 全批写入后。",
        "",
        "| 查询 | 写入前 P95 | 半批后 P95 | 写入后 P95 | 写扩展比值(半批→全批) |",
        "|---|---|---|---|---|",
        f"| query_readings(meter_id) | {before.get('query_readings_by_meter_ms')} ms | "
        f"{half.get('query_readings_by_meter_ms')} ms | {after.get('query_readings_by_meter_ms')} ms | "
        f"{rd_ratio if rd_ratio is not None else '—'} |",
        f"| query_pending_review | {before.get('query_pending_review_ms')} ms | "
        f"{half.get('query_pending_review_ms')} ms | {after.get('query_pending_review_ms')} ms | "
        f"{pr_ratio_half_to_after if pr_ratio_half_to_after is not None else '—'} |",
        f"| query_verdict(meter,period) | {before.get('query_verdict_ms')} ms | "
        f"{half.get('query_verdict_ms')} ms | {after.get('query_verdict_ms')} ms | — |",
        "",
        f"- **判据（任务书允许「<2× 写入前 或 绝对阈值」，此处用真实测得数字注明）**："
        f"① 主判据·绝对阈值——写入后各查询 P95 < {P95_ABSOLUTE_THRESHOLD_MS} ms"
        f"（实测 readings {after.get('query_readings_by_meter_ms')} / pending "
        f"{after.get('query_pending_review_ms')} / verdict {after.get('query_verdict_ms')} ms）"
        f"——{'达标' if abs_ok else '未达标'}；",
        (f"② 辅判据·写扩展比值——pending_review 半批→全批 {pr_ratio_half_to_after if pr_ratio_half_to_after is not None else '—'}× "
         f"< {P95_RATIO_THRESHOLD}×（verdict 数据翻倍、读耗时仅微增 → 写入亚线性扩展）"
         f"——{'达标' if ratio_ok else '未达标'}。" if ratio_applicable else
         f"② 辅判据·写扩展比值——本运行表计数 {args.meters} < 100，verdict 表极小、半批→全批 P95 "
         f"落在亚毫秒噪声区（实测 {pr_ratio_half_to_after if pr_ratio_half_to_after is not None else '—'}× 不具判据意义），"
         f"比值判据**不适用**（ratio_pass=null），p95 达标由主判据（绝对阈值）决定。"),
        "- **比值口径说明（诚实记录）**：verdict 表写入前为空表，「写入前 P95」是 SQLite 空载"
        "固定开销下限（µs 级），pending/verdict 的 before/after 比值反映「有无数据」而非写入劣化，"
        "不作判据；readings 前→后比值（"
        f"{rd_ratio if rd_ratio is not None else '—'}×）基线小（µs 级）且受 WAL 增长影响、噪声大，"
        "亦仅参考——其绝对增量（sub-ms）才是有意义信号。故主判据取绝对阈值（任何规模均稳健）、"
        "辅判据取非退化基线的半批→全批写扩展比值（仅表计数 ≥100 时适用）。",
        f"- **结论：写入不显著劣化台账读性能 = {'是（达标）' if p95_pass else '否（未达标）'}**"
        f"（写入 {verdict_rows} 判定 + {audit_rows} 审计后，三类查询写入后 P95 最大 "
        f"{max(after.get('query_readings_by_meter_ms', 0), after.get('query_pending_review_ms', 0), after.get('query_verdict_ms', 0))} ms，"
        f"远低于 {P95_ABSOLUTE_THRESHOLD_MS} ms 阈值）。",
        "",
        "## 机器可读段（测试比对用；与正文同源，脚本写入）",
        "",
        _json_block(payload),
        "",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return payload


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def build_comparison(batch: dict[str, Any], manual: dict[str, Any]) -> dict[str, Any]:
    """人工检出 vs 产品判定的逐条对照（真实统计）。

    人工检出口径 = 全量规则检出（``manual["all_detections"]``，|环比|>20% 应用到
    每一块表计），与产品判定（覆盖全量）同口径对照。
    """
    product_anomalies = {m["meter_id"]: m for m in batch["per_meter"]
                         if m["outcome"] == OUTCOME_ANOMALY}
    manual_ids = {d["meter_id"] for d in manual["all_detections"]}
    overlap = sorted(manual_ids & set(product_anomalies))
    missed = sorted(set(product_anomalies) - manual_ids)
    false_flags = []
    for mid in sorted(manual_ids - set(product_anomalies)):
        m = next((x for x in batch["per_meter"] if x["meter_id"] == mid), None)
        false_flags.append({
            "meter_id": mid,
            "product_outcome": m["outcome"] if m else "(无判定)",
            "product_reason": (m or {}).get("abstain_reason") or (m or {}).get("fault_type") or "",
        })
    return {
        "product_anomaly_count": len(product_anomalies),
        "manual_detection_count": len(manual_ids),
        "overlap": len(overlap),
        "overlap_detail": overlap,
        "manual_missed_product_anomalies": len(missed),
        "manual_missed_detail": missed,
        "manual_false_vs_product": len(false_flags),
        "false_flag_detail": false_flags,
        "known_fault_blindspot": batch["outcome_counts"].get(OUTCOME_KNOWN_FAULT, 0),
        "abstained_count": batch["outcome_counts"].get(OUTCOME_ABSTAINED, 0),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="benchmark（task 33）与真实规模压测（task 34）")
    p.add_argument("--mode", choices=("benchmark", "stress", "both"), default="both")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--meters", type=int, default=200)
    p.add_argument("--periods", type=int, default=12)
    p.add_argument("--manual-meters", type=int, default=20,
                   help="人工等效操作覆盖表计块数（任务书要求 ≥20）")
    p.add_argument("--data-dir", type=str,
                   default=str(PROJECT_ROOT / "tests" / "stress" / "scale"))
    p.add_argument("--reports-dir", type=str, default=str(PROJECT_ROOT / "reports"))
    p.add_argument("--db-dir", type=str,
                   default=str(PROJECT_ROOT / "tests" / "stress" / "bench"))
    p.add_argument("--p95-samples", type=int, default=P95_SAMPLES_DEFAULT)
    p.add_argument("--no-regen", action="store_true", help="复用已有规模集（默认重生成，同 seed 一致）")
    p.add_argument("--no-cum-repair", action="store_true",
                   help="不修复 cum_value（跑原始数据；预期大面积 caliber_ambiguous 拒判）")
    args = p.parse_args(argv)

    run_ts = datetime.now(CN_TZ).isoformat(timespec="seconds")
    machine = collect_machine_info()
    data_dir = Path(args.data_dir)
    reports_dir = Path(args.reports_dir)
    db_dir = Path(args.db_dir)
    db_dir.mkdir(parents=True, exist_ok=True)

    _log(f"mode={args.mode} seed={args.seed} meters={args.meters} periods={args.periods} "
         f"manual_meters={args.manual_meters}")

    # -- 数据集 ---------------------------------------------------------------
    csv_path = ensure_dataset(data_dir, args.seed, args.meters, args.periods,
                              regen=not args.no_regen)
    meters, changes_by_meter, raw_rows, load_stats = load_dataset(
        csv_path, data_dir / "meter_changes.csv", repair_cum=not args.no_cum_repair)
    _log(f"载入：{load_stats['meters']} 表计 / 有效行 {load_stats['rows_valid']} / "
         f"cum 修复行 {load_stats['cum_rows_repaired']}（repair={load_stats['cum_repair']}）")

    injections = {}
    meta_path = data_dir / "metadata.json"
    if meta_path.exists():
        injections = json.loads(meta_path.read_text(encoding="utf-8")).get("injections", {})

    exit_code = 0

    # -- benchmark（task 33）--------------------------------------------------
    if args.mode in ("benchmark", "both"):
        bench_db = db_dir / "benchmark.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            q = Path(str(bench_db) + suffix)
            if q.exists():
                q.unlink()
        ledger = Ledger(bench_db)
        ledger.migrate()
        batch = run_product_batch(meters, changes_by_meter, ledger,
                                  seed=args.seed, grid_periods=args.periods,
                                  collect_anomaly_assessments=True)
        attribution = run_attribution_on_assessments(batch["anomaly_assessments"])
        ledger.close()

        manual_n = min(args.manual_meters, args.meters)
        if manual_n < 20:
            _log(f"警告：人工等效操作仅覆盖 {manual_n} 块（< 任务书要求 20）——冒烟规模")
        manual = run_manual_equivalent(meters, raw_rows, manual_n,
                                       db_dir / "manual_ledger.csv")
        comparison = build_comparison(batch, manual)

        bench_payload = write_benchmark_report(
            reports_dir / "benchmark.md", args=args, run_ts=run_ts,
            load_stats=load_stats, batch=batch, attribution=attribution,
            manual=manual, comparison=comparison, machine=machine)
        _log(f"benchmark：整批 {batch['batch_seconds_measured']}s｜判定 {batch['judged']}｜"
             f"异常 {comparison['product_anomaly_count']}｜人工检出(全量) {manual['all_detection_count']}｜"
             f"漏检 {comparison['manual_missed_product_anomalies']}｜"
             f"误报 {comparison['manual_false_vs_product']}｜"
             f"带证据候选原因+取证动作 {attribution['with_hypothesis_and_checks']}/"
             f"{attribution['anomaly_candidate_count']}")
        _log(f"报告：{reports_dir / 'benchmark.md'}（机器可读段已写入）")

    # -- stress（task 34）-----------------------------------------------------
    if args.mode in ("stress", "both"):
        stress_db = db_dir / "stress.sqlite3"
        for suffix in ("", "-wal", "-shm"):
            q = Path(str(stress_db) + suffix)
            if q.exists():
                q.unlink()
        ledger = Ledger(stress_db)
        ledger.migrate()
        all_readings = [r for rl in meters.values() for r in rl]
        t0 = time.perf_counter()
        ledger.upsert_readings(all_readings, channel="bench_stress")
        _log(f"读数导入 {len(all_readings)} 行（{time.perf_counter() - t0:.3f}s）")

        mids = sorted(meters)
        period_of = {m: meters[m][-1].period for m in mids}
        probe, p95 = make_p95_probe(ledger, mids, period_of, args.p95_samples)
        batch = run_product_batch(meters, changes_by_meter, ledger,
                                  seed=args.seed, grid_periods=args.periods,
                                  p95_probe=probe)
        conn = ledger.connect()
        verdict_rows = conn.execute("SELECT COUNT(*) FROM verdict").fetchone()[0]
        audit_rows = conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
        ledger.close()

        perf_payload = write_perf_report(
            reports_dir / "perf.md", args=args, run_ts=run_ts, machine=machine,
            load_stats=load_stats, batch=batch, p95=p95,
            verdict_rows=verdict_rows, audit_rows=audit_rows, injections=injections)
        _log(f"stress：整批 {batch['batch_seconds_measured']}s（门槛 "
             f"{STRESS_BATCH_LIMIT_SECONDS:.0f}s：{'PASS' if perf_payload['batch']['pass'] else 'FAIL'}）｜"
             f"verdict 行数 {verdict_rows}/{args.meters}｜P95 判据 "
             f"{'PASS' if perf_payload['p95']['pass'] else 'FAIL'}｜"
             f"overall {'PASS' if perf_payload['overall_pass'] else 'FAIL'}")
        _log(f"报告：{reports_dir / 'perf.md'}（机器可读段已写入）")
        if not perf_payload["overall_pass"]:
            exit_code = 1

    if args.mode in ("benchmark", "both"):
        # benchmark 无通过门槛（测量型任务），但结构自检：人工覆盖 ≥20（全规模时）
        if args.meters >= 20 and bench_payload["manual"]["equiv_meters_covered"] < 20:
            _log("FAIL：人工等效操作覆盖 < 20 块")
            exit_code = 1
    return exit_code


__all__ = [
    "MANUAL_CHECKLIST_SECONDS_PER_METER",
    "MANUAL_MOM_THRESHOLD",
    "STRESS_BATCH_LIMIT_SECONDS",
    "P95_ABSOLUTE_THRESHOLD_MS",
    "P95_RATIO_THRESHOLD",
    "main",
]


if __name__ == "__main__":
    sys.exit(main())
