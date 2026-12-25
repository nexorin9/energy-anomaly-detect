# -*- coding: utf-8 -*-
"""task 33（benchmark）/ task 34（真实规模压测）验收测试。

纪律（与 scripts/bench_run.py 头注释一致）：
- 脚本经 subprocess **真实运行**，输出全部落 tmp_path，不污染仓库；
- 报告正文数字 == 脚本写入的机器可读段实测值（报告由脚本生成，不手写死数字）；
- 检出条数 / P95 / 写库行数 / 整批耗时均为**真实测量**，测试比对实测值而非硬编码。

机器可读段约定：每份报告文末 `````json ... ````  fenced block 是脚本写入的实测 payload，
测试用 :func:`_payload` 解析后与正文/重跑结果比对。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCH_RUN = PROJECT_ROOT / "scripts" / "bench_run.py"
REPORTS_DIR = PROJECT_ROOT / "reports"
OFFICIAL_BENCHMARK = REPORTS_DIR / "benchmark.md"
OFFICIAL_PERF = REPORTS_DIR / "perf.md"


def _run_bench(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, str(BENCH_RUN), *args],
        cwd=str(PROJECT_ROOT), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, env=env,
    )


def _payload(report_text: str) -> dict:
    m = re.search(r"```json\n(.*?)\n```", report_text, re.S)
    assert m, "报告缺少机器可读段（```json fenced block）——报告须由 bench_run.py 生成"
    return json.loads(m.group(1))


def _read(path: Path) -> str:
    assert path.exists(), f"报告不存在：{path}（先运行 scripts/bench_run.py）"
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 官方报告 fixture：缺失时自愈运行一次全量（benchmark + stress），保证断言真实执行
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def official_reports(tmp_path_factory) -> dict[str, dict]:
    if not (OFFICIAL_BENCHMARK.exists() and OFFICIAL_PERF.exists()):
        rc = _run_bench(["--mode", "both"], timeout=900)
        assert rc.returncode == 0, f"自愈生成官方报告失败：\n{rc.stdout}\n{rc.stderr}"
    return {
        "benchmark": _payload(_read(OFFICIAL_BENCHMARK)),
        "perf": _payload(_read(OFFICIAL_PERF)),
    }


# ---------------------------------------------------------------------------
# task 33：benchmark
# ---------------------------------------------------------------------------

class TestBenchmark:
    def test_script_runs_and_generates_report(self, tmp_path):
        """bench_run.py 可运行（subprocess，输出到 tmp）且生成 reports/benchmark.md，含必需段。"""
        rc = _run_bench([
            "--mode", "benchmark", "--meters", "20", "--periods", "12",
            "--data-dir", str(tmp_path / "scale"),
            "--reports-dir", str(tmp_path / "reports"),
            "--db-dir", str(tmp_path / "db"),
        ], timeout=300)
        assert rc.returncode == 0, f"bench_run 失败：\n{rc.stdout}\n{rc.stderr}"
        text = _read(tmp_path / "reports" / "benchmark.md")
        for section in ("数据与口径", "本产品跑批", "人工基线用时", "检出条数对比",
                        "候选原因", "机器可读段"):
            assert section in text, f"报告缺少必需段：{section}"
        # 人工台账（A4 登记产物）已写
        assert (tmp_path / "db" / "manual_ledger.csv").exists()

    def test_product_time_in_report_matches_measured(self, tmp_path):
        """报告正文的本产品整批用时 == 机器可读段实测值（脚本同源写入，非手写）。"""
        rc = _run_bench([
            "--mode", "benchmark", "--meters", "20", "--periods", "12",
            "--data-dir", str(tmp_path / "scale"),
            "--reports-dir", str(tmp_path / "reports"),
            "--db-dir", str(tmp_path / "db"),
        ], timeout=300)
        assert rc.returncode == 0, rc.stderr
        text = _read(tmp_path / "reports" / "benchmark.md")
        payload = _payload(text)
        batch_s = payload["product"]["batch_seconds_measured"]
        assert batch_s > 0, "整批耗时应为实测正值"
        # 正文表格里的「**{batch_s} s**」必须与机器可读段一致
        assert f"**{batch_s} s**" in text, "正文整批用时与机器可读段实测值不一致"
        # 内核 + 写库分解之和 ≈ 整批耗时（同源实测）
        assert abs(payload["product"]["kernel_seconds"]
                   + payload["product"]["write_seconds"] - batch_s) < 0.05

    def test_manual_equivalent_covers_20_with_measured_time(self, tmp_path):
        """人工等效操作覆盖 ≥20 块表计且有实测耗时记录（机器计时 + 清单经验值分标）。"""
        rc = _run_bench([
            "--mode", "benchmark", "--meters", "20", "--periods", "12",
            "--data-dir", str(tmp_path / "scale"),
            "--reports-dir", str(tmp_path / "reports"),
            "--db-dir", str(tmp_path / "db"),
        ], timeout=300)
        assert rc.returncode == 0, rc.stderr
        payload = _payload(_read(tmp_path / "reports" / "benchmark.md"))
        manual = payload["manual"]
        assert manual["equiv_meters_covered"] >= 20, "人工等效操作须覆盖 ≥20 块"
        assert manual["equiv_total_seconds_measured"] > 0, "须有实测耗时记录"
        assert manual["checklist_is_estimate"] is True, "清单耗时必须标注为经验值（非实测）"
        # 外推公式结构（T(N) = T(实测) × 系数）与「外推值，非实测」标注齐备
        assert "T(" in manual["equiv_extrapolation_formula"]
        assert "×" in manual["equiv_extrapolation_formula"]
        assert "外推" in manual["equiv_extrapolated_note"]
        assert "非实测" in manual["equiv_extrapolated_note"]

    def test_hypothesis_check_count_is_real_statistic(self, tmp_path):
        """「多给出的候选原因+取证动作条数」== 异常候选中 hypothesis 与 next_checks 均非空的条数（逐条重算）。"""
        rc = _run_bench([
            "--mode", "benchmark", "--meters", "20", "--periods", "12",
            "--data-dir", str(tmp_path / "scale"),
            "--reports-dir", str(tmp_path / "reports"),
            "--db-dir", str(tmp_path / "db"),
        ], timeout=300)
        assert rc.returncode == 0, rc.stderr
        payload = _payload(_read(tmp_path / "reports" / "benchmark.md"))
        product = payload["product"]
        cands = product["candidates"]
        assert product["anomaly_candidate_count"] == len(cands)
        # 逐条重算：hypothesis 与 next_checks 均非空（且引用证据行）的条数
        recomputed = sum(
            1 for c in cands
            if c["hypothesis_n"] > 0 and c["next_checks_n"] > 0
            and c["with_evidence_cause_and_checks"] and c["evidence_rows"] > 0
        )
        assert product["anomaly_candidates_with_hypothesis_and_checks"] == recomputed
        # 对照：人工基线给出的候选原因+取证动作 = 0（人工只登记表计+行号+偏差）
        assert "人工基线对照：0 条" in _read(tmp_path / "reports" / "benchmark.md")

    def test_full_rerun_detection_counts_deterministic(self, official_reports, tmp_path):
        """同 seed 全量重跑 benchmark：检出条数与官方报告一致（确定性）；耗时均为实测正值。"""
        official = official_reports["benchmark"]
        rc = _run_bench([
            "--mode", "benchmark",
            "--data-dir", str(tmp_path / "scale"),
            "--reports-dir", str(tmp_path / "reports"),
            "--db-dir", str(tmp_path / "db"),
        ], timeout=600)
        assert rc.returncode == 0, rc.stderr
        rerun = _payload(_read(tmp_path / "reports" / "benchmark.md"))
        # 判定分布确定性（同 seed → 同数据 → 同 outcome）
        assert rerun["product"]["outcome_counts"] == official["product"]["outcome_counts"]
        assert rerun["seed"] == official["seed"] == 42
        assert rerun["meters"] == official["meters"] == 200
        # 耗时每次实测略不同，但都须为正（真实测量，非写死）
        assert rerun["product"]["batch_seconds_measured"] > 0
        assert official["product"]["batch_seconds_measured"] > 0


# ---------------------------------------------------------------------------
# task 34：真实规模压测
# ---------------------------------------------------------------------------

class TestStress:
    def test_stress_smoke_runs_and_report_sections(self, tmp_path):
        """压测脚本小规模冒烟（--meters 20 --periods 12）可运行且 reports/perf.md 含必需段。"""
        rc = _run_bench([
            "--mode", "stress", "--meters", "20", "--periods", "12",
            "--data-dir", str(tmp_path / "scale"),
            "--reports-dir", str(tmp_path / "reports"),
            "--db-dir", str(tmp_path / "db"),
        ], timeout=300)
        assert rc.returncode == 0, f"压测冒烟失败：\n{rc.stdout}\n{rc.stderr}"
        text = _read(tmp_path / "reports" / "perf.md")
        for section in ("压测机器配置", "数据规模", "整批耗时", "写库", "P95", "机器可读段"):
            assert section in text, f"perf.md 缺少必需段：{section}"
        # 单机数字声明 + stress 不参与通过判定声明
        assert "单机数字" in text and "不参与通过判定" in text

    def test_stress_smoke_batch_under_limit_and_rows_match(self, tmp_path):
        """冒烟：整批耗时 < 600s（真实测量）且写库行数 == 表计数。"""
        rc = _run_bench([
            "--mode", "stress", "--meters", "20", "--periods", "12",
            "--data-dir", str(tmp_path / "scale"),
            "--reports-dir", str(tmp_path / "reports"),
            "--db-dir", str(tmp_path / "db"),
        ], timeout=300)
        assert rc.returncode == 0, rc.stderr
        payload = _payload(_read(tmp_path / "reports" / "perf.md"))
        assert payload["batch"]["seconds_measured"] < 600.0
        assert payload["batch"]["pass"] is True
        assert payload["db"]["verdict_rows"] == payload["meters"] == 20
        assert payload["db"]["rows_pass"] is True

    def test_stress_p95_write_does_not_degrade_reads(self, tmp_path):
        """P95 判据（真实测量）：写入后绝对阈值达标 且 半批→全批写扩展比值 < 2×。

        readings 前→后比值仅参考（基线 µs 级、受 WAL 增长影响、噪声大），不作判据——
        与 reports/perf.md「比值口径说明」一致。
        """
        rc = _run_bench([
            "--mode", "stress", "--meters", "20", "--periods", "12",
            "--data-dir", str(tmp_path / "scale"),
            "--reports-dir", str(tmp_path / "reports"),
            "--db-dir", str(tmp_path / "db"),
        ], timeout=300)
        assert rc.returncode == 0, rc.stderr
        payload = _payload(_read(tmp_path / "reports" / "perf.md"))
        p95 = payload["p95"]
        stages = p95["stages_ms"]
        assert {"before", "half", "after"} <= set(stages), "P95 须采写入前/半批/写入后三阶段"
        # 判据 1：写入后各查询绝对阈值（< 50ms）
        assert p95["criterion"]["absolute_pass"] is True
        for q in ("query_pending_review_ms", "query_verdict_ms", "query_readings_by_meter_ms"):
            assert stages["after"][q] < p95["criterion"]["absolute_threshold_ms"]
        # 判据 2（写扩展比值）：冒烟规模 20 表计 < 100，verdict 表极小、半批→全批 P95
        # 落在亚毫秒噪声区，比值判据不适用（ratio_pass=null），p95 达标由绝对阈值主判据决定。
        assert p95["criterion"]["ratio_applicable"] is False
        assert p95["criterion"]["ratio_pass"] is None
        assert p95["pass"] is True

    def test_full_stress_report_thresholds(self, official_reports):
        """全量压测官方报告：整批 < 600s、写库行数 == 200、P95 判据达标（全部真实测量）。"""
        payload = official_reports["perf"]
        assert payload["meters"] == 200 and payload["periods"] == 12
        assert payload["batch"]["seconds_measured"] < 600.0, "整批耗时须 < 10 分钟"
        assert payload["batch"]["pass"] is True
        assert payload["db"]["verdict_rows"] == 200, "verdict 表行数须 == 表计数 200"
        assert payload["db"]["rows_pass"] is True
        assert payload["p95"]["pass"] is True
        # 全量 200 表计：写扩展比值判据适用且达标（半批→全批 < 2×，真实测量）
        assert payload["p95"]["criterion"]["ratio_applicable"] is True
        assert payload["p95"]["criterion"]["ratio_pass"] is True, "全量写扩展比值须 < 2×"
        assert payload["overall_pass"] is True
        # 机器配置真实采集（非空）
        machine = payload["machine"]
        assert machine["cpu_count"] and machine["python_version"]
        assert machine["os"]
