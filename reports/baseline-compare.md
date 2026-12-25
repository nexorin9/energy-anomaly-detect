# 阈值法基线 vs 判定内核 对比报告（reports/baseline-compare.md）

> 生成时间：2026-12-23T00:15:10+08:00｜金标准：tests/gold/gold_cases.jsonl（63 例人工标注）｜可重跑：``python scripts/make_baseline_compare.py``（幂等，覆盖本报告）

> **阈值法基线** = 「固定阈值 + 环比偏差 > 20% 即报」的院内现有做法参照（``src/energy_detect/verdict/baseline_threshold.py``，THRESHOLD_RATIO=0.20）。
> **对比目的**：回答「多出来的到底是什么」——不是为了证明本产品更好看。两边同输入（金标准 case 构造的读数列表）、同输出结构（meter_id/period/dev_ratio/direction/source_row），逐条对拍。

## 0. 汇总（以金标准 expected_verdict 为 truth，异常类 = expected == anomaly）

| 指标 | 判定内核 | 阈值法基线 |
|---|---|---|
| 命中集合大小 | 15（判 anomaly） | 24（flagged） |
| precision | 1.0000（TP=15 FP=0） | 0.6250（TP=15 FP=9） |
| recall | 1.0000 | 1.0000 |
| 漏报（FN，金标准异常未报） | 0 | 0 |
| 坏表正确分流（13 例 expected=known_fault） | 13/13 = 100.0% | 0/13（无分流语义，见 §3） |
| 拒判例被误报为异常（17 例 expected=abstained） | 0 | 1（无拒判语义，见 §2） |

## 1. 命中集合与差集（每条带 case_id + source_row，可点回抄表源行）

- **内核判 anomaly 的命中集合**（15 例）：GOLD-001(行107)、GOLD-002(行107)、GOLD-003(行107)、GOLD-004(行107)、GOLD-005(行107)、GOLD-006(行107)、GOLD-007(行107)、GOLD-008(行107)、GOLD-009(行107)、GOLD-010(行107)、GOLD-011(行109)、GOLD-012(行109)、GOLD-013(行113)、GOLD-014(行111)、GOLD-015(行109)
- **基线 flagged 的命中集合**（24 例）：GOLD-001(行107)、GOLD-002(行107)、GOLD-003(行107)、GOLD-004(行107)、GOLD-005(行107)、GOLD-006(行107)、GOLD-007(行107)、GOLD-008(行107)、GOLD-009(行107)、GOLD-010(行107)、GOLD-011(行109)、GOLD-012(行109)、GOLD-013(行113)、GOLD-014(行111)、GOLD-015(行109)、GOLD-022(行107)、GOLD-023(行107)、GOLD-024(行107)、GOLD-025(行107)、GOLD-027(行107)、GOLD-028(行107)、GOLD-029(行107)、GOLD-030(行107)、GOLD-050(行106)
- **交集**（15 例）：GOLD-001、GOLD-002、GOLD-003、GOLD-004、GOLD-005、GOLD-006、GOLD-007、GOLD-008、GOLD-009、GOLD-010、GOLD-011、GOLD-012、GOLD-013、GOLD-014、GOLD-015

### 1.1 内核多出（= 基线漏掉的，0 例）

无——内核判异常的 15 例基线全部报出（阈值法在「大幅偏离」上召回不差，差在精确率与分流，见 §1.2 与 §3）。

### 1.2 基线多出（= 内核没报的，9 例，全部为基线误报）

| case_id | 源行号 | 金标准 | 内核判定 | 基线环比偏差 | 基线说明 |
|---|---|---|---|---|---|
| GOLD-022 | 107 | normal | 正常 | +22.6% | 环比偏差 +22.6% 超过阈值 20%，报异常 |
| GOLD-023 | 107 | normal | 正常 | +22.6% | 环比偏差 +22.6% 超过阈值 20%，报异常 |
| GOLD-024 | 107 | normal | 正常 | +22.0% | 环比偏差 +22.0% 超过阈值 20%，报异常 |
| GOLD-025 | 107 | normal | 正常 | +21.4% | 环比偏差 +21.4% 超过阈值 20%，报异常 |
| GOLD-027 | 107 | normal | 正常 | -22.7% | 环比偏差 -22.7% 超过阈值 20%，报异常 |
| GOLD-028 | 107 | normal | 正常（计划停用标记） | -100.0% | 环比偏差 -100.0% 超过阈值 20%，报异常 |
| GOLD-029 | 107 | normal | 正常（计划停用标记） | -100.0% | 环比偏差 -100.0% 超过阈值 20%，报异常 |
| GOLD-030 | 107 | normal | 正常（计划停用标记） | -100.0% | 环比偏差 -100.0% 超过阈值 20%，报异常 |
| GOLD-050 | 106 | abstained | 拒判（baseline_insufficient） | +36.0% | 环比偏差 +36.0% 超过阈值 20%，报异常 |

> 基线多出的 9 例可归为三类：桶内季节波动（GOLD-022~025、027，环比 21%~23% 但分桶基线下未超阈）、计划停用（GOLD-028~030，本期 0，内核走 planned_shutdown 标记而非异常）、基线不足（GOLD-050，仅 5 期历史，内核拒判）。

## 2. 拒判互补性（基线无拒判语义）

expected_verdict=abstained 共 17 例：内核正确拒判 17/17；**基线误报 1 例**（基线不看数据是否够判，只看环比数）。逐例：

| case_id | 源行号 | 金标准拒判原因 | 内核判定 | 基线 flagged | 基线环比偏差 | 基线说明 |
|---|---|---|---|---|---|---|
| GOLD-047 | 105 | baseline_insufficient | 拒判 | 否 | +2.6% | 环比偏差 +2.6% 未超阈值 20%，不报 |
| GOLD-048 | 106 | baseline_insufficient | 拒判 | 否 | +2.8% | 环比偏差 +2.8% 未超阈值 20%，不报 |
| GOLD-049 | 104 | baseline_insufficient | 拒判 | 否 | +2.0% | 环比偏差 +2.0% 未超阈值 20%，不报 |
| GOLD-050 | 106 | baseline_insufficient | 拒判 | 是 | +36.0% | 环比偏差 +36.0% 超过阈值 20%，报异常 |
| GOLD-051 | 110 | missing_rate_exceeded | 拒判 | 否 | +3.2% | 环比偏差 +3.2% 未超阈值 20%，不报 |
| GOLD-052 | 112 | missing_rate_exceeded | 拒判 | 否 | +1.1% | 环比偏差 +1.1% 未超阈值 20%，不报 |
| GOLD-053 | 120 | missing_rate_exceeded | 拒判 | 否 | +4.7% | 环比偏差 +4.7% 未超阈值 20%，不报 |
| GOLD-054 | 110 | missing_rate_exceeded | 拒判 | 否 | -0.4% | 环比偏差 -0.4% 未超阈值 20%，不报 |
| GOLD-055 | 107 | caliber_ambiguous | 拒判 | 否 | +0.3% | 环比偏差 +0.3% 未超阈值 20%，不报 |
| GOLD-056 | 107 | caliber_ambiguous | 拒判 | 否 | +0.0% | 环比偏差 +0.0% 未超阈值 20%，不报 |
| GOLD-057 | 107 | caliber_ambiguous | 拒判 | 否 | +0.0% | 环比偏差 +0.0% 未超阈值 20%，不报 |
| GOLD-058 | 107 | caliber_ambiguous | 拒判 | 否 | -0.7% | 环比偏差 -0.7% 未超阈值 20%，不报 |
| GOLD-059 | 107 | caliber_ambiguous | 拒判 | 否 | +0.0% | 环比偏差 +0.0% 未超阈值 20%，不报 |
| GOLD-060 | 107 | entity_unbound | 拒判 | 否 | +0.6% | 环比偏差 +0.6% 未超阈值 20%，不报 |
| GOLD-061 | 107 | entity_unbound | 拒判 | 否 | +0.4% | 环比偏差 +0.4% 未超阈值 20%，不报 |
| GOLD-062 | 107 | entity_unbound | 拒判 | 否 | -0.2% | 环比偏差 -0.2% 未超阈值 20%，不报 |
| GOLD-063 | 107 | entity_unbound | 拒判 | 否 | -0.7% | 环比偏差 -0.7% 未超阈值 20%，不报 |

## 3. 坏表分流互补性（本产品核心价值的量化）

expected_verdict=known_fault 共 13 例：**本产品正确分流 13/13 = 100.0%**（全部挂账 known_fault，不进待核查队列）；**阈值法基线把其中 0 例误报成异常**（基线无坏表分流语义）。逐例基线判定：

| case_id | fault_type | 源行号 | 基线 flagged | 基线环比偏差 | 基线说明 | 内核判定 |
|---|---|---|---|---|---|---|
| GOLD-034 | constant | 107 | 否 | +0.0% | 环比偏差 +0.0% 未超阈值 20%，不报 | known_fault（constant） |
| GOLD-035 | constant | 107 | 否 | +0.0% | 环比偏差 +0.0% 未超阈值 20%，不报 | known_fault（constant） |
| GOLD-036 | constant | 107 | 否 | +0.0% | 环比偏差 +0.0% 未超阈值 20%，不报 | known_fault（constant） |
| GOLD-037 | zero_rate | 109 | 否 | — | 上期为 0 无法算环比 | known_fault（zero_rate） |
| GOLD-038 | zero_rate | 110 | 否 | — | 上期为 0 无法算环比 | known_fault（zero_rate） |
| GOLD-039 | zero_rate | 108 | 否 | — | 上期为 0 无法算环比 | known_fault（zero_rate） |
| GOLD-040 | jump | 108 | 否 | +1.0% | 环比偏差 +1.0% 未超阈值 20%，不报 | known_fault（jump） |
| GOLD-041 | jump | 107 | 否 | +1.7% | 环比偏差 +1.7% 未超阈值 20%，不报 | known_fault（jump） |
| GOLD-042 | multiplier_mismatch | 107 | 否 | +0.0% | 环比偏差 +0.0% 未超阈值 20%，不报 | known_fault（multiplier_mismatch） |
| GOLD-043 | multiplier_mismatch | 107 | 否 | -2.4% | 环比偏差 -2.4% 未超阈值 20%，不报 | known_fault（multiplier_mismatch） |
| GOLD-044 | multiplier_mismatch | 107 | 否 | -0.7% | 环比偏差 -0.7% 未超阈值 20%，不报 | known_fault（multiplier_mismatch） |
| GOLD-045 | meter_change_step | 108 | 否 | -1.2% | 环比偏差 -1.2% 未超阈值 20%，不报 | known_fault（meter_change_step） |
| GOLD-046 | meter_change_step | 108 | 否 | +1.7% | 环比偏差 +1.7% 未超阈值 20%，不报 | known_fault（meter_change_step） |

**如实记录**：本金标准集上基线对坏表的误报数为 0——不是基线「认得」坏表，而是坏表的环比偏差恰好都小：10 例（恒值/跳变/倍率错配/换表阶跃）环比偏差 <20% 被静默当作「无异常」，另 3 例（零值率坏表）上期为 0 连环比都算不出。两种结局都不是分流：13 块坏表既没挂账、也没进待核查队列，直接从基线视野里消失。内核的价值在于把这 13 例**识别为已知故障并挂账**（R10），与真异常、正常、拒判四分开。

## 4. 多出来的到底是什么（结论）

1. **精确率**：内核 1.0000 vs 基线 0.6250（基线 FP=9：桶内波动/计划停用/基线不足全被硬报）；召回两边同为 1.0000。
2. **坏表分流**：内核 13/13 挂账 vs 基线 0/13（无此语义，坏表静默消失）。
3. **拒判语义**：内核 17/17 正确拒判 vs 基线误报 1 例（数据不够也硬判）。
4. **可追溯**：两边差集均逐条带 case_id + source_row 点回抄表源行；内核另有形态判别（step/drift/spike/outlier_cluster）、检测计划留痕与审计链，基线只有一个环比数。

> 每条误报/漏报/差集条目均可逐条点回 gold case_id 与抄表源行号（source_row）。
> 本报告由 scripts/make_baseline_compare.py 生成，数字为金标准实测，重跑幂等。
