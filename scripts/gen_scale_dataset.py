# -*- coding: utf-8 -*-
"""规模数据合成脚本（task 48）。

生成注入型合成规模集（200 表计 × 12 期 ≈ 2400 行读数 + 脏行 + 换表记录），
产出 utf-8/gb18030 双编码读数表、换表台账与元数据。**该数据集只用于压力与
鲁棒性测试，不参与通过判定**（见 tests/README.md 三层数据边界）。

字段与 ``energy_detect.models.MeterReading`` 逐字段对齐：可表达的行先构造
dataclass 再 ``to_row()`` 序列化；``period_value=null`` 的缺失行与脏行
（空编号/「待核」/「合计」汇总行）无法通过 MeterReading 的入参校验，按同一
列集以原始字典落盘，并在 ``flags`` 列标注原因。

同 seed 两次运行，数据文件内容逐字节一致（时间戳只进 metadata.json）。
"""
from __future__ import annotations

import argparse
import calendar
import csv
import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from energy_detect.models import ENERGY_UNITS, MeterReading  # noqa: E402

#: 输出列集（与 MeterReading.to_row() 一致）
COLUMNS = [
    "meter_id", "building_code", "dept_code", "energy_type", "unit",
    "read_ts", "period", "cum_value", "period_value", "multiplier",
    "meter_model", "status", "source_row", "flags",
]

BUILDINGS = ["门诊𬭸楼", "住院部䶮楼", "急诊㸣楼"]
DEPTS = ["KF-01", "NM-02", "SW-03", "YX-05", "MZ-07", "GHR-08", "OP-09", "IC-06"]
METER_MODELS = {"electric": "DTZ-2026", "water": "LX-15", "steam": "WR-40"}

#: 注入配额（表计下标区间互不重叠，保证各类计数确定）
N_CONSTANT = 8    # 恒值坏表
N_STEP = 6        # 阶跃异常
N_SPIKE = 6       # 尖峰异常
N_MISSING = 15    # 缺失率 > 30% 的表计
N_CHANGE = 6      # 中途换表（≥5）
DIRTY_ROWS = 7    # 脏行：空编号×3 + 「待核」×2 + 「合计」×2


def _add_months(y: int, m: int, k: int) -> tuple[int, int]:
    t = y * 12 + (m - 1) + k
    return t // 12, t % 12 + 1


def _month_list(n: int, end: tuple[int, int] = (2026, 10)) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    y, m = end
    for _ in range(n):
        out.append((y, m))
        y, m = _add_months(y, m, -1)
    return list(reversed(out))


def _read_ts(y: int, m: int) -> str:
    day = calendar.monthrange(y, m)[1]
    return f"{y:04d}-{m:02d}-{day:02d}T08:00:00+08:00"


def _make_meters(rng: random.Random, n: int, periods: int) -> list[dict]:
    """构造表计画像：类型/楼栋/科室/基线用量/注入标记。"""
    energies = (["electric"] * 110 + ["water"] * 60 + ["steam"] * 30)
    rng.shuffle(energies)
    prefix_of = {"electric": "E-M", "water": "E-L", "steam": "W"}
    meters = []
    for i in range(n):
        et = energies[i % len(energies)]
        m = {
            "meter_id": f"{prefix_of[et]}-{1000 + i}",
            "energy_type": et,
            "building_code": BUILDINGS[i % len(BUILDINGS)],
            "dept_code": DEPTS[(i * 3) % len(DEPTS)],
            "base": round(rng.uniform(200.0, 9000.0), 1),
            "cum0": round(rng.uniform(1000.0, 60000.0), 1),
            "mult": 1.0,
        }
        meters.append(m)
    return meters


def _series(rng: random.Random, m: dict, periods: int) -> list[float | None]:
    """按月基线 + 季节因子 + 噪声生成用量序列（未注入前）。"""
    seasonal = [1.0, 0.96, 1.02, 1.05, 1.12, 1.25, 1.3, 1.18, 1.05, 0.98, 0.94, 1.0]
    out = []
    for i in range(periods):
        v = m["base"] * seasonal[i % len(seasonal)] * (1 + rng.gauss(0, 0.03))
        out.append(round(max(v, 1.0), 1))
    return out


def _inject(meters: list[dict], rng: random.Random, periods: int) -> dict:
    """按互不重叠的下标区间注入故障/异常/缺失/换表，返回注入统计。"""
    n = len(meters)
    stats = {"constant": 0, "step": 0, "spike": 0, "missing_gt30": 0, "meter_change": 0}
    idx = 0

    def take(k: int) -> list[int]:
        nonlocal idx
        sel = list(range(idx, min(idx + k, n)))
        idx += k
        return sel

    # 恒值坏表：全期同一读数（status 仍为 normal，靠规则识别）
    for i in take(N_CONSTANT):
        const = meters[i]["base"]
        meters[i]["_const"] = const
        stats["constant"] += 1
    # 阶跃异常：从某期起用量抬升 1.6 倍（或下降 0.55 倍）
    for j, i in enumerate(take(N_STEP)):
        k = periods // 2 + (j % 3)
        meters[i]["_step"] = (k, 1.6 if j % 2 == 0 else 0.55)
        stats["step"] += 1
    # 尖峰异常：单期 ×2.5
    for i in take(N_SPIKE):
        meters[i]["_spike"] = rng.randint(2, periods - 2)
        stats["spike"] += 1
    # 缺失率 > 30%：随机 4-6 期置 None（nulls/(periods+1) 口径见金标准；
    # 规模集按 history 内缺失计，4/12=33.3% > 30%）
    for i in take(N_MISSING):
        nulls = set(rng.sample(range(periods), rng.randint(4, 6)))
        meters[i]["_null"] = nulls
        stats["missing_gt30"] += 1
    # 中途换表：第 periods//2 期重置 cum、倍率切换、用量阶跃
    for i in take(N_CHANGE):
        meters[i]["_change_at"] = periods // 2
        meters[i]["_change_mult_after"] = 2.0 if rng.random() < 0.5 else 1.0
        stats["meter_change"] += 1
    return stats


def generate(seed: int, meters_n: int, periods: int) -> tuple[list[dict], list[dict], dict]:
    rng = random.Random(seed)
    meters = _make_meters(rng, meters_n, periods)
    stats = _inject(meters, rng, periods)
    # 用量序列（含注入）一次性确定，保证可复现
    series_cache: dict[int, list[float | None]] = {}
    for i, m in enumerate(meters):
        s = _series(rng, m, periods)
        if "_const" in m:
            s = [m["_const"]] * periods
        if "_step" in m:
            k, factor = m["_step"]
            s = [round(v * (factor if j >= k else 1.0), 1) for j, v in enumerate(s)]
        if "_spike" in m:
            j = m["_spike"]
            s = [round(v * 2.5, 1) if k == j else v for k, v in enumerate(s)]
        if "_null" in m:
            s = [None if j in m["_null"] else v for j, v in enumerate(s)]
        series_cache[i] = s
    rows, changes = _build_rows(meters, series_cache, periods)
    meta = {"source": "synthetic", "seed": seed, "meters": meters_n,
            "periods": periods, "rows": len(rows),
            "valid_rows": sum(1 for r in rows if _is_valid(r)),
            "dirty_rows": DIRTY_ROWS, "meter_change_rows": len(changes),
            "injections": stats,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "files": ["readings.csv", "readings.xlsx", "readings_gb18030.csv",
                      "meter_changes.csv", "metadata.json"]}
    return rows, changes, meta


def _is_valid(r: dict) -> bool:
    return (bool(r["meter_id"]) and r["meter_id"] != "待核"
            and r["building_code"] != "合计" and r["period_value"] is not None
            and not r["flags"].startswith("dirty:"))


def _build_rows(meters, series_cache, periods):
    """生成读数行与换表台账；用量序列取自 series_cache（含注入修正）。"""
    rows: list[dict] = []
    changes: list[dict] = []
    months = _month_list(periods)
    source_row = 1
    for i, m in enumerate(meters):
        vals = series_cache[i]
        cum = m["cum0"]
        mult = m["mult"]
        change_at = m.get("_change_at")
        for j, (y, mo) in enumerate(months):
            if change_at is not None and j == change_at:
                changes.append({
                    "meter_id": m["meter_id"],
                    "old_meter_no": m["meter_id"] + "-OLD",
                    "new_meter_no": m["meter_id"],
                    "change_date": _read_ts(y, mo)[:10] + "T00:00:00+08:00",
                    "multiplier_before": mult,
                    "multiplier_after": m["_change_mult_after"],
                    "reason": "表计到期轮换（合成注入）",
                })
                cum = 100.0
                mult = m["_change_mult_after"]
            v = vals[j]
            source_row += 1
            # 先把本期用量累加进表底，再写行——自洽契约（spec.md R2 /
            # check_multiplier_consistency）：period_value = (cum[j] − cum[j−1])
            # × multiplier，即 cum 增量 = period_value / multiplier（换表后按
            # 新倍率方向）。缺失期（v=None）不贡献表底，其余读数相邻差分仍自洽。
            if v is not None:
                cum = cum + v / mult
            flags: list[str] = []
            if v is None:
                flags.append("missing")
            elif "_const" in m:
                flags.append("constant_suspect")
            row_dict = {
                "meter_id": m["meter_id"],
                "building_code": m["building_code"],
                "dept_code": m["dept_code"],
                "energy_type": m["energy_type"],
                "unit": ENERGY_UNITS[m["energy_type"]],
                "read_ts": _read_ts(y, mo),
                "period": f"{y:04d}-{mo:02d}",
                # cum 全精度输出（不 round）：内核 R2 自洽校验 rel_tol=1e-6，
                # 舍入到 0.1 会让相邻差分偏离 period/multiplier 超容差 → 整批被拒判。
                "cum_value": cum,
                "period_value": v,
                "multiplier": mult,
                "meter_model": METER_MODELS[m["energy_type"]],
                "status": "normal",
                "source_row": source_row,
                "flags": "|".join(flags),
            }
            if v is not None:
                reading = MeterReading(
                    meter_id=row_dict["meter_id"],
                    building_code=row_dict["building_code"],
                    dept_code=row_dict["dept_code"],
                    energy_type=row_dict["energy_type"],
                    unit=row_dict["unit"],
                    read_ts=datetime.fromisoformat(row_dict["read_ts"]),
                    cum_value=row_dict["cum_value"],
                    period_value=v,
                    multiplier=mult,
                    meter_model=row_dict["meter_model"],
                    status="normal",
                    source_row=source_row,
                    flags=tuple(flags),
                )
                row_dict = reading.to_row()
            rows.append(row_dict)
    for k in range(DIRTY_ROWS):
        source_row += 1
        if k < 3:
            dirty = {"meter_id": "", "building_code": BUILDINGS[k % 3],
                     "dept_code": DEPTS[k], "energy_type": "electric",
                     "unit": "kWh", "read_ts": _read_ts(2026, 10),
                     "period": "2026-10", "cum_value": 0.0,
                     "period_value": None, "multiplier": 1.0,
                     "meter_model": "", "status": "normal",
                     "source_row": source_row, "flags": "dirty:empty_meter_id"}
        elif k < 5:
            dirty = {"meter_id": "待核", "building_code": BUILDINGS[0],
                     "dept_code": DEPTS[0], "energy_type": "water",
                     "unit": "m3", "read_ts": _read_ts(2026, 10),
                     "period": "2026-10", "cum_value": 0.0,
                     "period_value": None, "multiplier": 1.0,
                     "meter_model": "", "status": "normal",
                     "source_row": source_row, "flags": "dirty:pending_check"}
        else:
            dirty = {"meter_id": "", "building_code": "合计",
                     "dept_code": "", "energy_type": "electric",
                     "unit": "kWh", "read_ts": _read_ts(2026, 10),
                     "period": "2026-10", "cum_value": 0.0,
                     "period_value": 999999.0, "multiplier": 1.0,
                     "meter_model": "", "status": "normal",
                     "source_row": source_row, "flags": "dirty:summary_row"}
        rows.append(dirty)
    return rows, changes


def _write_csv(path: Path, rows: list[dict], encoding: str = "utf-8") -> None:
    with open(path, "w", encoding=encoding, newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r[k] is None else r[k]) for k in COLUMNS})


def _write_xlsx(path: Path, rows: list[dict]) -> None:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    # 固定文档属性时间，减少非必要差异（容器级时间戳仍可能随运行变化）
    wb.properties.created = datetime(2026, 1, 1, tzinfo=timezone.utc)
    wb.properties.modified = datetime(2026, 1, 1, tzinfo=timezone.utc)
    ws = wb.active
    ws.title = "readings"
    ws.append(COLUMNS)
    for r in rows:
        ws.append([r[k] for k in COLUMNS])
    for ci, col in enumerate(COLUMNS, start=1):
        ws.column_dimensions[get_column_letter(ci)].width = max(10, len(col) + 2)
    wb.save(path)


def _write_changes_csv(path: Path, changes: list[dict]) -> None:
    cols = ["meter_id", "old_meter_no", "new_meter_no", "change_date",
            "multiplier_before", "multiplier_after", "reason"]
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for c in changes:
            w.writerow(c)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="合成分项用能规模数据集（压力/鲁棒性用，不参与通过判定）")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--out", type=str,
                   default=str(PROJECT_ROOT / "tests" / "stress" / "scale"))
    p.add_argument("--meters", type=int, default=200)
    p.add_argument("--periods", type=int, default=12)
    args = p.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows, changes, meta = generate(args.seed, args.meters, args.periods)

    _write_csv(out_dir / "readings.csv", rows)
    _write_csv(out_dir / "readings_gb18030.csv", rows, encoding="gb18030")
    _write_xlsx(out_dir / "readings.xlsx", rows)
    _write_changes_csv(out_dir / "meter_changes.csv", changes)
    (out_dir / "metadata.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[合成规模集] seed={args.seed} meters={args.meters} periods={args.periods}")
    print(f"  读数行 {meta['rows']}（有效 {meta['valid_rows']}，脏行 {meta['dirty_rows']}）")
    print(f"  换表台账 {len(changes)} 行；注入：{meta['injections']}")
    print(f"  输出目录：{out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
