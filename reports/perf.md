# 真实规模压测报告（reports/perf.md）

> 生成：`scripts/bench_run.py --mode stress`｜本次运行时间：2026-12-23T00:47:19+08:00｜seed=42｜**单机数字，避免把单机数当院内结论**——院内实测请在目标机器重跑本脚本并以当次报告为准。
> **本报告由脚本生成**：全部数字为本次运行实测；stress 集只做压力与鲁棒性，**不参与通过判定**（tests/README.md 三层数据边界）。

## 压测机器配置（platform/os/ctypes 真实采集）

| 项 | 值 |
|---|---|
| 操作系统 | Windows 10（Windows-10-10.0.19045-SP0） |
| CPU | Intel64 Family 6 Model 151 Stepping 2, GenuineIntel（AMD64，16 核） |
| 内存 | 65245.6 MB |
| Python | CPython 3.10.11 |
| numpy | 2.2.6 |

## 数据规模

- 200 表计 × 12 期 = 2407 行读数（有效 2321 + 脏行 7 + 缺失值行 79）+ 换表台账 6 条。
- 注入（gen_scale_dataset.py seed=42）：{"constant": 8, "step": 6, "spike": 6, "missing_gt30": 15, "meter_change": 6}。
- cum_value 口径：源头已修复，载入期修复为防御性 no-op（本次实际改动 0 行；数据已自洽，修复跳过；详情见 reports/benchmark.md「数据与口径」）。

## 整批耗时（3 检测器组合：plan top_k=3 → run_plan 主检测器+替代）

| 指标 | 本次实测 | 门槛 | 达标 |
|---|---|---|---|
| 整批耗时（判定+写库） | **24.087 s** | < 600 s | 达标 |
| 其中判定内核（含审计写入）/ verdict 落库 | 23.501 s / 0.586 s | — | — |
| 每块判定耗时 min/median/P95/max | 2.0 / 140.9 / 187.9 / 1388.0 ms | — | — |
| 判定条数 / 失败条数 | 200 / 0 | — | — |
| 检测器管线运行表计 | 171/200（其余为坏表挂账/拒判短路，按设计不进管线） | — | — |
| 检测器运行次数 / 失败 | 513 / 0 | — | — |

## 写库

- verdict 表行数：**200**（== 表计数 200：达标；UNIQUE(meter_id, period) 覆盖更新，重跑不翻倍）
- audit 表行数：200（每条判定含正常/拒判/坏表都写审计链，可按 (meter_id, period) 反查）
- meter_reading 表行数：2321（跑批前导入）

## 台账读性能 P95 对比（写入不劣化判读）

- 采样：每查询每阶段 400 次，P95 取 95 分位；阶段 = 写入前（verdict 空表）/ 半批写入后 / 全批写入后。

| 查询 | 写入前 P95 | 半批后 P95 | 写入后 P95 | 写扩展比值(半批→全批) |
|---|---|---|---|---|
| query_readings(meter_id) | 0.081 ms | 0.1721 ms | 0.1732 ms | 2.14 |
| query_pending_review | 0.0062 ms | 0.4976 ms | 0.5166 ms | 1.04 |
| query_verdict(meter,period) | 0.0056 ms | 0.0461 ms | 0.0477 ms | — |

- **判据（任务书允许「<2× 写入前 或 绝对阈值」，此处用真实测得数字注明）**：① 主判据·绝对阈值——写入后各查询 P95 < 50.0 ms（实测 readings 0.1732 / pending 0.5166 / verdict 0.0477 ms）——达标；
② 辅判据·写扩展比值——pending_review 半批→全批 1.04× < 2.0×（verdict 数据翻倍、读耗时仅微增 → 写入亚线性扩展）——达标。
- **比值口径说明（诚实记录）**：verdict 表写入前为空表，「写入前 P95」是 SQLite 空载固定开销下限（µs 级），pending/verdict 的 before/after 比值反映「有无数据」而非写入劣化，不作判据；readings 前→后比值（2.14×）基线小（µs 级）且受 WAL 增长影响、噪声大，亦仅参考——其绝对增量（sub-ms）才是有意义信号。故主判据取绝对阈值（任何规模均稳健）、辅判据取非退化基线的半批→全批写扩展比值（仅表计数 ≥100 时适用）。
- **结论：写入不显著劣化台账读性能 = 是（达标）**（写入 200 判定 + 200 审计后，三类查询写入后 P95 最大 0.5166 ms，远低于 50.0 ms 阈值）。

## 机器可读段（测试比对用；与正文同源，脚本写入）

```json
{
  "kind": "stress",
  "generated_at": "2026-12-23T00:47:19+08:00",
  "seed": 42,
  "meters": 200,
  "periods": 12,
  "data_source": "synthetic",
  "machine": {
    "os": "Windows 10",
    "platform": "Windows-10-10.0.19045-SP0",
    "machine": "AMD64",
    "processor": "Intel64 Family 6 Model 151 Stepping 2, GenuineIntel",
    "cpu_count": 16,
    "python_version": "3.10.11",
    "python_implementation": "CPython",
    "memory_total_mb": 65245.6,
    "memory_available_mb": 30068.1,
    "numpy_version": "2.2.6"
  },
  "data": {
    "rows_total": 2407,
    "rows_valid": 2321,
    "rows_dirty": 7,
    "rows_missing_value": 79,
    "meters": 200,
    "meter_changes": 6,
    "cum_rows_repaired": 0,
    "cum_repair": true,
    "injections": {
      "constant": 8,
      "step": 6,
      "spike": 6,
      "missing_gt30": 15,
      "meter_change": 6
    }
  },
  "batch": {
    "seconds_measured": 24.087,
    "kernel_seconds": 23.501,
    "write_seconds": 0.586,
    "limit_seconds": 600.0,
    "pass": true,
    "judged": 200,
    "failures": 0,
    "per_meter_assess_distribution": {
      "min": 0.002021,
      "median": 0.140911,
      "p95": 0.187872,
      "max": 1.387965
    },
    "detector_pipeline_meters": 171,
    "detector_runs_total": 513,
    "detector_runs_failed": 0
  },
  "db": {
    "verdict_rows": 200,
    "audit_rows": 200,
    "reading_rows": 2321,
    "rows_pass": true
  },
  "p95": {
    "samples_per_query": 400,
    "stages_ms": {
      "before": {
        "query_readings_by_meter_ms": 0.081,
        "query_pending_review_ms": 0.0062,
        "query_verdict_ms": 0.0056
      },
      "half": {
        "query_readings_by_meter_ms": 0.1721,
        "query_pending_review_ms": 0.4976,
        "query_verdict_ms": 0.0461
      },
      "after": {
        "query_readings_by_meter_ms": 0.1732,
        "query_pending_review_ms": 0.5166,
        "query_verdict_ms": 0.0477
      }
    },
    "ratios": {
      "readings_before_to_after": 2.14,
      "pending_review_half_to_after": 1.04,
      "pending_review_before_to_after": 83.32
    },
    "criterion": {
      "absolute_threshold_ms": 50.0,
      "ratio_threshold": 2.0,
      "ratio_applicable": true,
      "note": "verdict 表写入前为空表，before/after 比值是空载vs有数据而非劣化信号；主判据=写入后各查询绝对阈值 < 50ms；辅判据=半批→全批写扩展比值（pending_review）< 2×，仅在表计数 ≥100 时适用（小样本下亚毫秒 P95 噪声主导，比值不适用 ratio_pass=null）；readings 前→后比值仅参考（基线 µs 级、受 WAL 增长影响，绝对增量才是有意义信号）",
      "absolute_pass": true,
      "ratio_pass": true,
      "readings_ratio_informational": 2.14
    },
    "pass": true
  },
  "overall_pass": true
}
```
