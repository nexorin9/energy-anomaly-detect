# benchmark：人工翻查基线用时 vs 本产品跑批用时（reports/benchmark.md）

> 生成：`scripts/bench_run.py --mode benchmark`｜本次运行时间：2026-12-23T00:39:59+08:00｜seed=42｜数据：C:\Agent-CFRS4\projects\round_130_20261124_064702\energy-anomaly-detect\tests\stress\scale（source=synthetic，合成注入集）
> **本报告由脚本生成**：正文全部数字为本次运行实测/统计值，文末机器可读段供测试比对；耗时数字每次运行会略不同，属正常（判定条数为确定性，同 seed 可复现）。

## 数据与口径

- 规模：200 表计 × 12 期 = 2407 行（有效读数 2321，脏行 7，缺失值行 79，换表台账 6 条）。
- 脏行（空编号×3/「待核」×2/「合计」×2）与 `period_value=null` 缺失行不进内核读数（与入站 adapter 口径一致）；缺失率按 12 期网格计（`grid_periods=12`——内核缺省按首末有效期跨度推断网格，尾部缺失期会低估缺失率，如 E-M-1030 真实 33% 被推断为 11%；金标准对拍同样显式传网格期数）。
- **cum_value 口径（源头已修复）**：`gen_scale_dataset.py` 曾存在 cum_value 列 off-by-one（写行未累加本期用量、方向 v×mult 而非 v÷mult），会让多数表计被内核 R2 拒判为 caliber_ambiguous、检测器管线跑不起来。源头已修复（lead，附回归测试 test_gen_scale_cum_consistency）。本脚本载入期修复为**防御性 no-op**：先校验段内 R2 自洽，已自洽则原样跳过——本次运行实际改动 **0 行**（0 = 数据已自洽）。`--no-cum-repair` 可跑修复前数据作对照（产品正确拒判，证明 R2 闸门在干活）。
- stress 集只做压力与鲁棒性，**不参与通过判定**（tests/README.md 三层数据边界）；本报告的检出条数是「注入型合成集上的实测对照」，不得当产品准确率对外引用。

## 本产品跑批（实测）

| 指标 | 本次实测 |
|---|---|
| 整批耗时（判定+写库） | **22.335 s**（判定内核含审计写入 21.782 s / verdict 落库 0.553 s） |
| 判定条数 | 200 / 200 |
| 异常候选（anomaly） | 7 |
| 正常（normal） | 164 |
| 拒判（abstained） | 21 |
| 坏表挂账（known_fault） | 8 |
| 失败条数 | 0 |
| 每块判定耗时 min/median/P95/max | 1.9 / 142.1 / 163.2 / 1006.0 ms |
| 检测器管线实际运行表计 | 171/200（plan top_k=3：主检测器+替代，seed=42；检测器运行 513 次、失败 0 次） |

## 人工基线用时（两个口径，分开标注）

### 口径一：清单经验值外推（惊艳点对照用；经验值，待现场实测校准）

| 动作（scripts/bench_manual.md） | 经验耗时 |
|---|---|
| A1 翻出本期与往期抄表行 | ~40 s/块 |
| A2 手工算环比/均值偏差 | ~30 s/块 |
| A3 判环比 >20% 并记表计与源行号 | ~30 s/块 |
| A4 登记待核查台账 | ~20 s/块 |
| **单块合计** | **~120 s/块** |

- 20 块抽样（清单口径）：≈ 2400 s ≈ 40.0 分钟（经验值，非实测）
- **全量 200 块外推**：120 s × 200 = 24000 s ≈ **6.67 小时**（外推值，非实测）
- 与 spec.md 惊艳点「约 3–4 小时」同量级（小时级）；本清单逐动作计四项、口径偏保守。现场复核请按 bench_manual.md 第 5 节回填实测值后重跑本脚本。

### 口径二：人工等效操作机器计时（真实执行计时样本 ≥20 块；外推值，非实测）

- 计时样本覆盖：**20 块**（meter_id 升序前 N 块，确定性）；A1–A4 逐动作真实执行（翻行=全源表扫描定位，偏差=真实算术，判阈=|环比|>20%，登记=写 manual_ledger.csv）。
- 实测总耗时：**0.003971 s**（机器执行耗时，单块均值 0.20 ms）；各动作均值：A1_翻行 0.19 ms、A2_算偏差 0.01 ms、A3_判阈记录 0.00 ms、A4_登记台账 0.00 ms
- 外推公式：`T(200) = T(20) × (200/20)` = **0.039710 s**（外推值，非实测；机器执行耗时，非人工耗时——人工耗时以口径一经验值为准）。
- 该口径的作用：验证动作清单可执行、可复现并给出机器计时。**检出条数对照**则把同一人工判据（|环比|>20%）应用到**全量 200 块**表计（与产品判定同覆盖），见下表——否则「人工漏检」只是「人工没翻到」，不能说明规则盲区。

## 检出条数对比（同 seed 同数据，逐条可对照）

| 口径 | 条数 | 说明 |
|---|---|---|
| 本产品异常候选 | 7 | E-L-1010(step_up/high)、E-L-1012(step_up/high)、E-L-1017(deviation_low/low)、E-M-1009(step_down/low)、E-M-1013(step_down/low)、E-M-1019(deviation_low/low)、W-1011(step_down/low) |
| 人工环比 >20% 检出（全量 200 块） | 3 | E-L-1070(环比+21.6%)、E-M-1030(环比-21.6%)、E-M-1033(环比-21.4%) |
| 人工漏检（产品异常、人工未检出） | **7** | 形态类异常：阶跃/尖峰在最后一期环比上多 <20%，人工规则看不到 |
| 人工误报（人工检出、产品未判异常） | **3** | E-L-1070(产品判 normal)、E-M-1030(产品判 abstained)、E-M-1033(产品判 abstained) |
| 产品坏表挂账（人工规则的分流盲区） | 8 | 恒值坏表环比=0，人工既检不出也不会登记；产品主动分流「已知异常·挂账」不淹没队列 |
| 产品拒判（数据不足/口径不明不硬判） | 21 | 人工规则会把数据不足的表计当正常放过或误报 |

> 拒判/坏表明细（真实统计）：拒判原因 caliber_ambiguous×6、missing_rate_exceeded×15；坏表类型 constant×8。其中 `caliber_ambiguous` 含换表表计——内核 R2 校验按设计不做换表分段（见 engine/binding.check_multiplier_consistency docstring），换表点 cum 重置使其拒判，属既知局限、非数据缺陷。

> 对照结论（真实数字）：人工基线在本合成集上（全量规则检出）3 条、与产品异常候选交集 0 条——人工漏掉全部 7 条形态类异常，并对环比噪声/数据不足表计产生 3 条误报；产品另给出 8 条坏表分流与 21 条显式拒判。

## 本产品多给出的「带证据行的候选原因 + 取证动作」（真实统计）

- 异常候选中 **hypothesis 与 next_checks 均非空且引用证据行** 的条数：**7 / 7**（归因走模板降级路径 gateway=None——基准/压测不依赖模型网关；候选原因措辞受限「疑似/候选原因」，无定性结论词，逐条引用证据行 source_row 可点回抄表源行）。
- 人工基线对照：0 条（人工只登记「表计+行号+偏差」，无候选原因、无取证动作）。

| meter_id | 期间 | 形态/方向 | dev_ratio | 证据行 | 候选原因数 | 取证动作数 | 引用源行 |
|---|---|---|---|---|---|---|---|
| E-L-1010 | 2026-10 | step_up/high | +47.2% | 3 | 3 | 3 | [128, 129, 130]… |
| E-L-1012 | 2026-10 | step_up/high | +41.7% | 3 | 3 | 3 | [151, 152, 153]… |
| E-L-1017 | 2026-10 | deviation_low/low | -33.7% | 3 | 3 | 3 | [207, 208, 209]… |
| E-M-1009 | 2026-10 | step_down/low | -48.5% | 3 | 1 | 1 | [115, 116, 117]… |
| E-M-1013 | 2026-10 | step_down/low | -48.3% | 3 | 1 | 1 | [167, 168, 169]… |
| E-M-1019 | 2026-10 | deviation_low/low | -32.6% | 3 | 3 | 3 | [231, 232, 233]… |
| W-1011 | 2026-10 | step_down/low | -43.5% | 3 | 1 | 1 | [138, 139, 140]… |

## 机器可读段（测试比对用；与正文同源，脚本写入）

```json
{
  "kind": "benchmark",
  "generated_at": "2026-12-23T00:39:59+08:00",
  "seed": 42,
  "meters": 200,
  "periods": 12,
  "data_source": "synthetic",
  "cum_repair": true,
  "product": {
    "batch_seconds_measured": 22.335,
    "kernel_seconds": 21.782,
    "write_seconds": 0.553,
    "judged": 200,
    "outcome_counts": {
      "anomaly": 7,
      "normal": 164,
      "abstained": 21,
      "known_fault": 8
    },
    "failures": 0,
    "per_meter_assess_distribution": {
      "min": 0.001923,
      "median": 0.142051,
      "p95": 0.163244,
      "max": 1.005994
    },
    "detector_pipeline_meters": 171,
    "detector_runs_total": 513,
    "detector_runs_failed": 0,
    "anomaly_candidates_with_hypothesis_and_checks": 7,
    "anomaly_candidate_count": 7,
    "candidates": [
      {
        "meter_id": "E-L-1010",
        "period": "2026-10",
        "anomaly_type": "step_up",
        "direction": "high",
        "dev_ratio": 0.4725,
        "evidence_rows": 3,
        "hypothesis_n": 3,
        "hypothesis": [
          "疑似换表或倍率变更未同步台账",
          "疑似阶跃性负荷投入（新设备投运）",
          "疑似抄表口径切换"
        ],
        "next_checks_n": 3,
        "next_checks": [
          "核对换表台账（meter_change）",
          "核对倍率前后取值",
          "现场核查阶跃时点有无设备投运"
        ],
        "cited_source_rows": [
          128,
          129,
          130
        ],
        "mode": "template-fallback",
        "with_evidence_cause_and_checks": true
      },
      {
        "meter_id": "E-L-1012",
        "period": "2026-10",
        "anomaly_type": "step_up",
        "direction": "high",
        "dev_ratio": 0.4174,
        "evidence_rows": 3,
        "hypothesis_n": 3,
        "hypothesis": [
          "疑似换表或倍率变更未同步台账",
          "疑似阶跃性负荷投入（新设备投运）",
          "疑似抄表口径切换"
        ],
        "next_checks_n": 3,
        "next_checks": [
          "核对换表台账（meter_change）",
          "核对倍率前后取值",
          "现场核查阶跃时点有无设备投运"
        ],
        "cited_source_rows": [
          151,
          152,
          153
        ],
        "mode": "template-fallback",
        "with_evidence_cause_and_checks": true
      },
      {
        "meter_id": "E-L-1017",
        "period": "2026-10",
        "anomaly_type": "deviation_low",
        "direction": "low",
        "dev_ratio": -0.3373,
        "evidence_rows": 3,
        "hypothesis_n": 3,
        "hypothesis": [
          "疑似季节性回落或停用检修",
          "疑似分项计量错位",
          "疑似采集缺数导致本期用量偏低"
        ],
        "next_checks_n": 3,
        "next_checks": [
          "核对同期历史与作息安排",
          "确认该层有无停用 / 检修计划",
          "回查采集通道缺失时段"
        ],
        "cited_source_rows": [
          207,
          208,
          209
        ],
        "mode": "template-fallback",
        "with_evidence_cause_and_checks": true
      },
      {
        "meter_id": "E-M-1009",
        "period": "2026-10",
        "anomaly_type": "step_down",
        "direction": "low",
        "dev_ratio": -0.4848,
        "evidence_rows": 3,
        "hypothesis_n": 1,
        "hypothesis": [
          "未知异常形态：候选原因待模型恢复后重跑或人工判定"
        ],
        "next_checks_n": 1,
        "next_checks": [
          "人工复核原始证据行"
        ],
        "cited_source_rows": [
          115,
          116,
          117
        ],
        "mode": "template-fallback",
        "with_evidence_cause_and_checks": true
      },
      {
        "meter_id": "E-M-1013",
        "period": "2026-10",
        "anomaly_type": "step_down",
        "direction": "low",
        "dev_ratio": -0.4832,
        "evidence_rows": 3,
        "hypothesis_n": 1,
        "hypothesis": [
          "未知异常形态：候选原因待模型恢复后重跑或人工判定"
        ],
        "next_checks_n": 1,
        "next_checks": [
          "人工复核原始证据行"
        ],
        "cited_source_rows": [
          167,
          168,
          169
        ],
        "mode": "template-fallback",
        "with_evidence_cause_and_checks": true
      },
      {
        "meter_id": "E-M-1019",
        "period": "2026-10",
        "anomaly_type": "deviation_low",
        "direction": "low",
        "dev_ratio": -0.3264,
        "evidence_rows": 3,
        "hypothesis_n": 3,
        "hypothesis": [
          "疑似季节性回落或停用检修",
          "疑似分项计量错位",
          "疑似采集缺数导致本期用量偏低"
        ],
        "next_checks_n": 3,
        "next_checks": [
          "核对同期历史与作息安排",
          "确认该层有无停用 / 检修计划",
          "回查采集通道缺失时段"
        ],
        "cited_source_rows": [
          231,
          232,
          233
        ],
        "mode": "template-fallback",
        "with_evidence_cause_and_checks": true
      },
      {
        "meter_id": "W-1011",
        "period": "2026-10",
        "anomaly_type": "step_down",
        "direction": "low",
        "dev_ratio": -0.4354,
        "evidence_rows": 3,
        "hypothesis_n": 1,
        "hypothesis": [
          "未知异常形态：候选原因待模型恢复后重跑或人工判定"
        ],
        "next_checks_n": 1,
        "next_checks": [
          "人工复核原始证据行"
        ],
        "cited_source_rows": [
          138,
          139,
          140
        ],
        "mode": "template-fallback",
        "with_evidence_cause_and_checks": true
      }
    ],
    "abstain_reason_counts": {
      "missing_rate_exceeded": 15,
      "caliber_ambiguous": 6
    },
    "fault_type_counts": {
      "constant": 8
    }
  },
  "manual": {
    "checklist_seconds_per_meter": 120.0,
    "checklist_actions_seconds": {
      "A1_翻行": 40.0,
      "A2_算偏差": 30.0,
      "A3_判阈记录": 30.0,
      "A4_登记台账": 20.0
    },
    "checklist_is_estimate": true,
    "checklist_note": "经验值，待现场实测校准（scripts/bench_manual.md 第 5 节回填）",
    "checklist_estimate_sample_seconds": 2400.0,
    "checklist_estimate_full_seconds": 24000.0,
    "checklist_estimate_full_hours": 6.67,
    "equiv_meters_covered": 20,
    "equiv_total_seconds_measured": 0.003971,
    "equiv_action_mean_seconds": {
      "A1_翻行": 0.000191,
      "A2_算偏差": 6e-06,
      "A3_判阈记录": 0.0,
      "A4_登记台账": 0.0
    },
    "equiv_extrapolation_formula": "T(200) = T(20实测) × (200/20)",
    "equiv_extrapolated_full_seconds": 0.03971,
    "equiv_extrapolated_note": "外推值，非实测；且为机器执行耗时，非人工耗时",
    "detection_count_full": 3,
    "detections_full": [
      {
        "meter_id": "E-L-1070",
        "period": "2026-10",
        "source_row": 853,
        "mom": 0.2156
      },
      {
        "meter_id": "E-M-1030",
        "period": "2026-07",
        "source_row": 370,
        "mom": -0.2162
      },
      {
        "meter_id": "E-M-1033",
        "period": "2026-09",
        "source_row": 408,
        "mom": -0.2141
      }
    ],
    "detection_count_timed_sample": 0,
    "detection_basis_note": "检出条数对照采用全量规则检出（人工判据 |环比|>20% 应用到每一块表计，与产品判定同覆盖全量）；计时口径仅覆盖前 N 块用于验证动作清单可执行",
    "ledger_csv": "C:\\Agent-CFRS4\\projects\\round_130_20261124_064702\\energy-anomaly-detect\\tests\\stress\\bench\\manual_ledger.csv"
  },
  "comparison": {
    "product_anomaly_count": 7,
    "manual_detection_count": 3,
    "overlap": 0,
    "overlap_detail": [],
    "manual_missed_product_anomalies": 7,
    "manual_missed_detail": [
      "E-L-1010",
      "E-L-1012",
      "E-L-1017",
      "E-M-1009",
      "E-M-1013",
      "E-M-1019",
      "W-1011"
    ],
    "manual_false_vs_product": 3,
    "false_flag_detail": [
      {
        "meter_id": "E-L-1070",
        "product_outcome": "normal",
        "product_reason": ""
      },
      {
        "meter_id": "E-M-1030",
        "product_outcome": "abstained",
        "product_reason": "missing_rate_exceeded"
      },
      {
        "meter_id": "E-M-1033",
        "product_outcome": "abstained",
        "product_reason": "missing_rate_exceeded"
      }
    ],
    "known_fault_blindspot": 8,
    "abstained_count": 21
  },
  "machine": {
    "os": "Windows 10",
    "platform": "Windows-10-10.0.19045-SP0",
    "machine": "AMD64",
    "processor": "Intel64 Family 6 Model 151 Stepping 2, GenuineIntel",
    "cpu_count": 16,
    "python_version": "3.10.11",
    "python_implementation": "CPython",
    "memory_total_mb": 65245.6,
    "memory_available_mb": 30426.3,
    "numpy_version": "2.2.6"
  }
}
```
