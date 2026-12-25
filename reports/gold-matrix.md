# 金标准对拍矩阵（reports/gold-matrix.md）

> 生成时间：2026-12-23T00:27:04+08:00｜金标准：tests/gold/gold_cases.jsonl（63 例人工标注）

## 三指标（门槛写死在 spec.md）

| 指标 | 实测 | 门槛 | 达标 |
|---|---|---|---|
| precision | 1.0000 | ≥ 0.90 | 达标 |
| recall | 1.0000 | ≥ 0.60 | 达标 |
| 拒判率 | 0.2698 | ≥ 0.05 | 达标 |
| 应分流样本正确分流率 | 1.0000 | —（参考） | — |

## 判定分布

| 内核判定 | 条数 |
|---|---|
| anomaly | 15 |
| normal | 18 |
| abstained | 17 |
| known_fault | 13 |

混淆矩阵（异常类）：TP=15 FP=0 FN=0

## 误报（FP：内核判异常、金标准非异常）

无。

## 漏报（FN：金标准异常、内核未判异常）

无。

## 全部不一致用例（含坏表/拒判分流细节）

无——63 例全部与金标准一致。

## 异常形态精化不一致（outcome 一致、anomaly_type 不同，仅记录不判失败）

| case_id | 期望形态 | 内核形态 | 源行号 |
|---|---|---|---|
| GOLD-001 | step_up | deviation_high | 107 |
| GOLD-002 | step_up | deviation_high | 107 |
| GOLD-003 | step_up | deviation_high | 107 |
| GOLD-004 | step_down | deviation_low | 107 |
| GOLD-005 | step_down | deviation_low | 107 |
| GOLD-006 | drift | deviation_high | 107 |
| GOLD-007 | drift | deviation_high | 107 |
| GOLD-008 | spike | deviation_high | 107 |
| GOLD-009 | spike | deviation_high | 107 |
| GOLD-010 | spike | deviation_high | 107 |
| GOLD-011 | outlier_cluster | step_up | 109 |
| GOLD-012 | outlier_cluster | step_up | 109 |

> 每条误报/漏报均可逐条点回 gold case_id 与抄表源行号（source_row）。
> 门槛未达标时须在本报告与 task proof 中如实记录实测值与差距原因，不得靠调参掩盖。
