# -*- coding: utf-8 -*-
"""数据集脚本测试（task 48）。

通过 importlib 直接加载 ``scripts/`` 下两个脚本并调用其 ``main``，输出全部
落在 tmp_path，不污染仓库（tests/stress/scale 由脚本按需生成，不入库）。
"""
from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def scale_runs(tmp_path_factory):
    """同 seed 跑两次 gen_scale_dataset，返回 (out1, out2, mod)。"""
    mod = _load("gen_scale_dataset")
    base = tmp_path_factory.mktemp("scale")
    out1 = base / "run1"
    out2 = base / "run2"
    assert mod.main(["--seed", "42", "--out", str(out1)]) == 0
    assert mod.main(["--seed", "42", "--out", str(out2)]) == 0
    return out1, out2, mod


def test_gen_scale_deterministic_same_seed(scale_runs):
    """① 同 seed 两次运行，readings.csv 逐字节一致。"""
    out1, out2, _ = scale_runs
    b1 = (out1 / "readings.csv").read_bytes()
    b2 = (out2 / "readings.csv").read_bytes()
    assert b1 and b1 == b2, "同 seed 两次生成的 readings.csv 不一致"


def test_gen_scale_row_counts(scale_runs):
    """② 产出行数 ≥2400；剔除脏行与缺失后的有效行 ≥2000。"""
    out1, _, _ = scale_runs
    meta = json.loads((out1 / "metadata.json").read_text(encoding="utf-8"))
    assert meta["source"] == "synthetic"  # ③ metadata 带 source=synthetic
    assert meta["seed"] == 42
    rows = list(csv.DictReader((out1 / "readings.csv").open(encoding="utf-8")))
    assert len(rows) >= 2400, f"总行数不足：{len(rows)}"
    assert meta["rows"] == len(rows)
    valid = [
        r for r in rows
        if r["meter_id"] and r["meter_id"] != "待核"
        and r["building_code"] != "合计"
        and r["period_value"] != ""
        and not r["flags"].startswith("dirty:")
    ]
    assert len(valid) >= 2000, f"有效行数不足：{len(valid)}"
    assert meta["valid_rows"] == len(valid)


def test_gen_scale_outputs_exist(scale_runs):
    out1, _, _ = scale_runs
    for name in ("readings.csv", "readings.xlsx", "readings_gb18030.csv",
                 "meter_changes.csv", "metadata.json"):
        assert (out1 / name).exists(), f"缺少产物：{name}"
    changes = list(csv.DictReader((out1 / "meter_changes.csv").open(encoding="utf-8")))
    assert len(changes) >= 5, "换表台账须 ≥5 条"


def test_gb18030_roundtrip(scale_runs):
    """⑤ gb18030 编码可读回，且生僻字楼栋名往返一致。"""
    out1, _, _ = scale_runs
    with open(out1 / "readings.csv", encoding="utf-8", newline="") as f:
        utf8_rows = list(csv.DictReader(f))
    with open(out1 / "readings_gb18030.csv", encoding="gb18030", newline="") as f:
        gb_rows = list(csv.DictReader(f))
    assert len(gb_rows) == len(utf8_rows)
    bld_u = {r["building_code"] for r in utf8_rows}
    bld_g = {r["building_code"] for r in gb_rows}
    assert bld_u == bld_g, "gb18030 往返后楼栋集合不一致"
    assert "门诊𬭸楼" in bld_g and "住院部䶮楼" in bld_g and "急诊㸣楼" in bld_g, (
        "缺少生僻字楼栋名")
    # 抽一行数值核对往返无损
    sample_u = utf8_rows[10]
    sample_g = gb_rows[10]
    assert sample_u["period_value"] == sample_g["period_value"]
    assert sample_u["meter_id"] == sample_g["meter_id"]


def test_fetch_degrade_without_cache(tmp_path, monkeypatch, capsys):
    """④a 断网（探测失败）且无缓存 → 退出码 2，报错含「合成规模集」。"""
    mod = _load("fetch_public_dataset")
    monkeypatch.setattr(mod, "http_head_ok", lambda url, timeout=5.0: False)
    rc = mod.main(["--cache-dir", str(tmp_path / "empty_cache")])
    out = capsys.readouterr().out
    assert rc == 2
    assert "合成规模集" in out, f"报错文本须引导到合成规模集：{out}"
    assert "公开集不可得" in out


def test_fetch_degrade_with_cache(tmp_path, monkeypatch, capsys):
    """④b 断网但预置合格缓存 → 走缓存，退出码 0。"""
    mod = _load("fetch_public_dataset")
    monkeypatch.setattr(mod, "http_head_ok", lambda url, timeout=5.0: False)
    cache = tmp_path / "cache"
    cache.mkdir()
    for src in mod.PUBLIC_SOURCES:
        path = cache / src["filename"]
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(src["required_columns"] + ["padding"])
            for i in range(500):  # 撑过 min_bytes 校验
                w.writerow([f"x{i}"] * (len(src["required_columns"]) + 1))
        assert src["min_bytes"] < path.stat().st_size
    rc = mod.main(["--cache-dir", str(cache)])
    out = capsys.readouterr().out
    assert rc == 0, f"有合格缓存时应退出码 0：{out}"
    assert ("跳过" in out) or ("使用本地缓存" in out), f"应走缓存路径：{out}"
    assert str(cache) in out or "public_cache" not in out


def test_fetch_idempotent_second_run(tmp_path, monkeypatch, capsys):
    """幂等：第二次运行仍跳过已校验缓存，不触发下载。"""
    mod = _load("fetch_public_dataset")
    calls = []
    monkeypatch.setattr(
        mod, "http_head_ok",
        lambda url, timeout=5.0: calls.append(url) or False)
    cache = tmp_path / "cache2"
    cache.mkdir()
    for src in mod.PUBLIC_SOURCES:
        path = cache / src["filename"]
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(src["required_columns"])
            for i in range(500):
                w.writerow([f"y{i}"] * len(src["required_columns"]))
    assert mod.main(["--cache-dir", str(cache)]) == 0
    assert calls == [], "缓存校验通过时不应再做网络探测"


def test_gen_scale_cum_consistency(scale_runs):
    """回归守卫：规模集 cum 链自洽（spec.md R2 契约，用内核自己的判据校验）。

    历史 bug（bench-stress 在 task 33/34 前置发现）：生成器先写行再累加
    （off-by-one）且换表后 +v*mult 而非 +v/mult，致 95.9% 相邻对不自洽，
    内核 R2 把 173/200 表计拒判为 caliber_ambiguous，基准/压测数字全假。
    本测试用 ``engine.binding.check_multiplier_consistency`` 锁定修复：
    同表计同段内相邻读数 period_value == (cum[j]−cum[j−1]) × multiplier。
    """
    from datetime import datetime

    from energy_detect.engine.binding import check_multiplier_consistency
    from energy_detect.models import MeterReading

    out1, _, _ = scale_runs
    rows = list(csv.DictReader((out1 / "readings.csv").open(encoding="utf-8")))
    changes = list(csv.DictReader((out1 / "meter_changes.csv").open(encoding="utf-8")))
    change_dates = {c["meter_id"]: c["change_date"][:10] for c in changes}

    by_meter: dict[str, list[MeterReading]] = {}
    for r in rows:
        mid = r["meter_id"]
        if not mid or mid == "待核" or r["building_code"] == "合计" \
                or r["period_value"] == "" or r["flags"].startswith("dirty:"):
            continue
        reading = MeterReading(
            meter_id=mid,
            building_code=r["building_code"],
            dept_code=r["dept_code"],
            energy_type=r["energy_type"],
            unit=r["unit"],
            read_ts=datetime.fromisoformat(r["read_ts"]),
            cum_value=float(r["cum_value"]),
            period_value=float(r["period_value"]),
            multiplier=float(r["multiplier"]),
            status=r["status"],
            source_row=int(r["source_row"]),
        )
        by_meter.setdefault(mid, []).append(reading)

    checked = 0
    inconsistent = []
    for mid, readings in by_meter.items():
        readings.sort(key=lambda x: x.read_ts)
        change_date = change_dates.get(mid)
        prev = None
        prev_new_segment = True
        for r in readings:
            in_new_segment = change_date is not None and r.read_ts.strftime("%Y-%m-%d") >= change_date
            # 仅校验同段内相邻对（跨段不比对，R1）
            if prev is not None and in_new_segment == prev_new_segment:
                checked += 1
                if not check_multiplier_consistency(prev, r):
                    inconsistent.append((mid, r.period, prev.period_value, r.cum_value - prev.cum_value))
            prev = r
            prev_new_segment = in_new_segment

    assert checked > 1000, f"自洽校验样本不足：{checked}"
    assert not inconsistent, (
        f"{len(inconsistent)}/{checked} 相邻对 cum 不自洽（R2 契约破坏），"
        f"示例：{inconsistent[:5]}"
    )
