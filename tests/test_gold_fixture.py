# -*- coding: utf-8 -*-
"""金标准夹具校验（task 5）。

本测试对 ``tests/gold/gold_cases.jsonl`` 做**纯数据**校验：结构、词汇表、
编号连续性、以及用 history/current 现算的算术自洽性。校验过程不加载、
不调用任何判定规则模块——夹具与校验必须独立于被测内核，否则失去对拍意义。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import pytest

GOLD_PATH = Path(__file__).resolve().parent / "gold" / "gold_cases.jsonl"

VERDICTS = {"normal", "anomaly", "abstained", "known_fault"}
DIRECTIONS = {"high", "low"}
ANOMALY_TYPES = {
    "deviation_high", "deviation_low", "step_up", "step_down",
    "drift", "spike", "outlier_cluster",
}
ABSTAIN_REASONS = {
    "baseline_insufficient", "missing_rate_exceeded",
    "caliber_ambiguous", "entity_unbound",
}
FAULT_TYPES = {
    "constant", "zero_rate", "jump", "multiplier_mismatch", "meter_change_step",
}
REQUIRED_KEYS = {
    "case_id", "is_negative", "scenario", "annotator_role", "input",
    "expected_verdict", "expected_direction", "expected_anomaly_type",
    "expected_abstain_reason", "expected_fault_type", "expected_basis",
}
INPUT_KEYS = {
    "meter_id", "building_code", "dept_code", "energy_type", "period",
    "history", "current", "schedule", "meter_changes", "missing_rate",
    "platform_reading",
}
READING_KEYS = {
    "read_ts", "cum_value", "period_value", "multiplier", "status",
    "source_row",
}
#: 负样本 = normal + known_fault + abstained（anomaly 才是正样本）
NEGATIVE_VERDICTS = {"normal", "known_fault", "abstained"}


def _load_cases() -> list[dict]:
    text = GOLD_PATH.read_text(encoding="utf-8")
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


CASES = _load_cases()
IDS = [c["case_id"] for c in CASES]


def _mean_dev(case: dict) -> tuple[float, float]:
    """用 history/current 现算偏离：dev = (current − mean(history)) / mean(history)。"""
    hist = case["input"]["history"]
    vals = [h["period_value"] for h in hist if h["period_value"] is not None]
    mean = sum(vals) / len(vals)
    cur = case["input"]["current"]["period_value"]
    return mean, (cur - mean) / mean


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


# ---------------------------------------------------------------- 1. 规模与占比
def test_total_and_negative_ratio():
    assert len(CASES) >= 60, f"金标准用例数不足：{len(CASES)}"
    counts: dict[str, int] = {}
    for c in CASES:
        counts[c["expected_verdict"]] = counts.get(c["expected_verdict"], 0) + 1
    assert counts.get("anomaly") == 15
    assert counts.get("normal") == 18
    assert counts.get("known_fault") == 13
    assert counts.get("abstained") == 17
    neg = sum(1 for c in CASES if c["is_negative"])
    assert neg / len(CASES) >= 0.50, f"负样本占比过低：{neg}/{len(CASES)}"
    # is_negative 与四态一致：仅 anomaly 不是负样本
    for c in CASES:
        assert c["is_negative"] == (c["expected_verdict"] in NEGATIVE_VERDICTS)


# ---------------------------------------------------------------- 2. 结构与词汇表
def test_required_fields_and_vocabulary():
    for c in CASES:
        cid = c["case_id"]
        assert REQUIRED_KEYS <= set(c), f"{cid} 缺字段：{REQUIRED_KEYS - set(c)}"
        assert INPUT_KEYS <= set(c["input"]), f"{cid} input 缺字段"
        v = c["expected_verdict"]
        assert v in VERDICTS, f"{cid} 未知判定：{v}"
        for h in c["input"]["history"]:
            assert READING_KEYS <= set(h), f"{cid} history 行缺字段"
        assert READING_KEYS <= set(c["input"]["current"]), f"{cid} current 缺字段"
        if v == "anomaly":
            assert c["expected_direction"] in DIRECTIONS, f"{cid} 方向非法"
            assert c["expected_anomaly_type"] in ANOMALY_TYPES, f"{cid} 形态非法"
            assert c["expected_abstain_reason"] == ""
            assert c["expected_fault_type"] == ""
        elif v == "abstained":
            assert c["expected_abstain_reason"] in ABSTAIN_REASONS, f"{cid} 拒判原因非法"
            assert c["expected_direction"] == ""
            assert c["expected_anomaly_type"] == ""
            assert c["expected_fault_type"] == ""
        elif v == "known_fault":
            assert c["expected_fault_type"] in FAULT_TYPES, f"{cid} 故障类型非法"
            assert c["expected_direction"] == ""
            assert c["expected_anomaly_type"] == ""
            assert c["expected_abstain_reason"] == ""
        else:  # normal
            assert c["expected_direction"] == ""
            assert c["expected_anomaly_type"] == ""
            assert c["expected_abstain_reason"] == ""
            assert c["expected_fault_type"] == ""
        assert isinstance(c["scenario"], str) and c["scenario"]
        assert isinstance(c["annotator_role"], str) and c["annotator_role"]


# ---------------------------------------------------------------- 3. case_id 连续
def test_case_id_unique_and_sequential():
    assert len(set(IDS)) == len(IDS), "case_id 重复"
    for i, cid in enumerate(IDS, start=1):
        assert cid == f"GOLD-{i:03d}", f"case_id 不连续：第 {i} 条为 {cid}"


# ---------------------------------------------------------------- 4. 算术自洽
def test_anomaly_arithmetic():
    for c in CASES:
        if c["expected_verdict"] != "anomaly":
            continue
        cid = c["case_id"]
        hist = c["input"]["history"]
        vals = [h["period_value"] for h in hist if h["period_value"] is not None]
        assert len(vals) >= 6, f"{cid} 异常用例有效历史须 ≥6 期"
        mean, dev = _mean_dev(c)
        assert abs(dev) > 0.30, f"{cid} |dev|={dev:.4f} 未超 30% 阈值"
        direction = c["expected_direction"]
        assert (dev > 0 and direction == "high") or (
            dev < 0 and direction == "low"), f"{cid} 偏离符号与方向不符"
        atype = c["expected_anomaly_type"]
        if atype in ("step_up", "step_down"):
            assert abs(dev) >= 0.35, f"{cid} 阶跃用例 |dev| 须 ≥0.35"
        if atype == "spike":
            hmax = max(vals)
            cur = c["input"]["current"]["period_value"]
            assert cur >= hmax * 1.3 - 1e-9, (
                f"{cid} 尖峰用例 current 须比 history 最大值高 ≥30%")


def test_normal_arithmetic():
    for c in CASES:
        if c["expected_verdict"] != "normal":
            continue
        cid = c["case_id"]
        cur = c["input"]["current"]
        if cur["status"] == "stopped":
            # 计划停用：判 normal 的前提是 status=stopped（不判故障不判异常）
            assert cur["period_value"] == 0, f"{cid} 停用用例 period_value 应为 0"
            continue
        _, dev = _mean_dev(c)
        assert abs(dev) <= 0.30, f"{cid} 正常用例 |dev|={dev:.4f} 超过 30%"


def test_known_fault_signatures():
    for c in CASES:
        if c["expected_verdict"] != "known_fault":
            continue
        cid, ftype = c["case_id"], c["expected_fault_type"]
        hist = c["input"]["history"]
        if ftype == "constant":
            tail = hist[-3:]
            assert all(h["period_value"] is not None for h in tail)
            assert len({h["period_value"] for h in tail}) == 1, f"{cid} 末 3 期不恒值"
            assert all(h["status"] == "normal" for h in tail), f"{cid} 恒值期 status 须 normal"
        elif ftype == "zero_rate":
            zeros = sum(1 for h in hist if h["period_value"] == 0)
            assert zeros / len(hist) > 0.5, f"{cid} 零值占比须 >50%"
        elif ftype == "jump":
            hit = False
            for a, b in zip(hist, hist[1:]):
                if b["period_value"] is None:
                    continue
                diff = b["cum_value"] - a["cum_value"]
                if diff > 2 * b["period_value"] * b["multiplier"]:
                    hit = True
            assert hit, f"{cid} 须存在 cum 差分 > 2×period_value×multiplier 的期"
        elif ftype == "multiplier_mismatch":
            assert c["input"]["meter_changes"] == [], (
                f"{cid} 倍率错位用例不得有换表记录解释")
            hit = False
            for a, b in zip(hist, hist[1:]):
                if b["period_value"] is None:
                    continue
                diff = b["cum_value"] - a["cum_value"]
                if diff <= 0:
                    continue
                r = b["period_value"] / (diff * b["multiplier"])
                if r >= 2 and abs(r - round(r)) < 0.05:
                    hit = True
            assert hit, f"{cid} 须存在 period_value 与 cum差分×multiplier 的 ≥2 整数倍错位"
        elif ftype == "meter_change_step":
            changes = c["input"]["meter_changes"]
            assert changes, f"{cid} 换表用例 meter_changes 不得为空"
            lo = _ts(hist[0]["read_ts"])
            hi = _ts(hist[-1]["read_ts"])
            for ch in changes:
                d = _ts(ch["change_date"])
                assert lo <= d <= hi, f"{cid} change_date 须落在 history 期间内"


def test_abstain_conditions():
    for c in CASES:
        if c["expected_verdict"] != "abstained":
            continue
        cid, reason = c["case_id"], c["expected_abstain_reason"]
        hist = c["input"]["history"]
        cur = c["input"]["current"]
        if reason == "baseline_insufficient":
            assert len(hist) < 6, f"{cid} 基线不足用例 history 须 <6 期"
        elif reason == "missing_rate_exceeded":
            nulls = sum(1 for h in hist if h["period_value"] is None)
            rate = c["input"]["missing_rate"]
            assert rate > 0.30, f"{cid} 缺失率须 >30%"
            assert abs(rate - nulls / (len(hist) + 1)) < 1e-6, (
                f"{cid} missing_rate 须与 null 计数吻合："
                f"{rate} vs {nulls}/{len(hist) + 1}")
        elif reason == "caliber_ambiguous":
            pr = c["input"]["platform_reading"]
            assert pr is not None, f"{cid} 口径冲突用例须给 platform_reading"
            rel = abs(pr["period_value"] - cur["period_value"]) / cur["period_value"]
            assert rel > 0.05, f"{cid} 平台与抄表读数须相差 >5%（现 {rel:.1%}）"
        elif reason == "entity_unbound":
            alts = c["input"].get("alt_meter_ids", [])
            assert c["input"]["meter_id"] == "" or alts, (
                f"{cid} 实体未绑定用例须 meter_id 为空或 alt_meter_ids 非空")


def test_source_row_unique_increasing():
    for c in CASES:
        rows = [h["source_row"] for h in c["input"]["history"]]
        rows.append(c["input"]["current"]["source_row"])
        assert len(set(rows)) == len(rows), f"{c['case_id']} source_row 重复"
        assert rows == sorted(rows), f"{c['case_id']} source_row 须递增"


# ---------------------------------------------------------------- 5. 防自证循环
def test_fixture_does_not_reference_rule_modules():
    """测试源码不得引用判定内核模块路径（夹具校验是纯数据，不是对拍实现）。

    禁用模式以拼接方式构造，避免本文件自身出现被禁的字面量。
    """
    src = Path(__file__).read_text(encoding="utf-8")
    forbidden = [
        "from energy_detect." + "engine",
        "import energy_detect." + "verdict",
        "energy_detect." + "batch",
    ]
    for pat in forbidden:
        assert pat not in src, f"测试源码引用了规则模块：{pat}"


# ---------------------------------------------------------------- 6. 判定依据
def test_expected_basis_cites_rules():
    for c in CASES:
        basis = c["expected_basis"]
        assert isinstance(basis, str) and basis.strip(), (
            f"{c['case_id']} expected_basis 不得为空")
        assert re.search(r"R\d+", basis) or "源行" in basis, (
            f"{c['case_id']} expected_basis 须引用 spec 规则号或源行")
