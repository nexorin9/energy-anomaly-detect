# 分项用能异常检测系统

> 动力科能源管理岗把每月分项抄表放进投递目录，几分钟内拿到按异常度排序的待核查清单——每条写明表计、期间、偏离幅度、方向与依据行号，逐条点回抄表原表核对。

本系统面向医院动力科的分项计量场景：把「200 多块分项表计逐块翻查找异常」这件每天靠人眼和 Excel 的活，变成一条可复核的批处理流水线。读数进来，判定出去，每条判定都能点回抄表原表的那一行。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 动力科能源管理岗 | 月度抄表 / 采集结算后 1–3 个工作日 | 按偏离幅度排序的待核查清单，每条含表计、楼栋、科室、期间、偏离倍数、方向与抄表源行号 |
| 巡检班 | 拿到核查单当日，下去现场核查前 | 带证据行与基线对比的核查单，可导出 xlsx 直接打印带下去 |
| 院办节能考核岗 | 季度 / 年度节能考核 | 月度节能量核查报表与坏表挂账清单（只读知会，不参与判定） |
| 信息科接口岗 | 院内系统对接或口径变更时 | 三条入站取数形态的字段规范与错误码语义，能看出哪一步取不到数、为什么 |

## 能力要点

- **一次跑批出待核查清单**，不再逐块翻表：200 多块表计的翻查从约 3–4 小时压到分钟级，人只处理排在前面的那几条。
- **每条判定都能点回抄表原表行号**，不用凭印象回忆「是哪块表哪一期」；证据行里带着往期实测值与本期基线，现场核查时对着抄表本就能算一遍。
- **分清「表坏了」和「用能偏了」**：恒值、零值率异常、跳变、倍率错配、换表阶跃这类坏表先分流挂账，不混进待核查队列把巡检班淹掉。
- **口径不明就说口径不明**：历史期数不足、缺失率超阈、倍率对不上、实体没绑定，一律判「不可判定」而不是硬判成异常。
- **结论回流成经验库**：巡检班核查完写回的结论，下一轮同类异常会自动带出上次结论，判断「是不是上次那个问题」不必翻记录。
- **确认前不产生任何外发**：机器只出候选，是否派单由能源岗逐条点确认；幂等写回保证同一块表同一期不会重复开单。

## 快速开始

### 依赖

- Python ≥ 3.10
- 运行时依赖：`openpyxl`（抄表 xlsx/csv 读取）、`pandas`（报表与导出）、`httpx`（院内平台与 ITSM 通信）
- 检测引擎依赖：`numpy`、`scikit-learn`
- 桌面壳依赖：`PySide6` ≥ 6.6

### 安装

```bash
# 1. 建虚拟环境（院内 Windows 桌面办公机同理）
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 2. 装依赖
pip install -r requirements.txt

# 3. 以可编辑模式装本项目（让 `energy_detect` 可被 import）
pip install -e .
```

### 配置

凭据一律从环境变量读，**不在代码里硬编码**；`.env.example` 只给占位值。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `ENERGY_METER_TOKEN` | 无（必填） | 能源监测平台 REST 读接口的 Bearer token |
| `ENERGY_DB_DSN` | 无（必填） | 能源平台后台库只读连接串（Oracle / MySQL） |
| `ENERGY_DB_USER` | 无（必填） | 只读账号，仅授予视图读权限 |
| `ENERGY_DB_PASSWORD` | 无（必填） | 只读账号口令 |
| `ITSM_TOKEN` | 无（必填） | 院内 ITSM 工单系统写回 token |
| `ITSM_BASE_URL` | 无（必填） | ITSM 服务根地址 |
| `ENERGY_METER_BASE_URL` | 无（必填） | 能源监测平台服务根地址 |
| `MODEL_BASE_URL` | 无（模型不可达时回落规则路由） | 院内 OpenAI-compatible 端点 |
| `MODEL_API_KEY` | 无 | 模型端点凭据 |
| `MODEL_MODEL` | 无 | 模型名 |
| `MODEL_TIMEOUT_S` | `20` | 单次调用超时秒数 |
| `MODEL_MAX_RETRIES` | `2` | 失败重试次数（5xx 才重试，4xx 立即降级） |

### 构建与验证

```bash
# 跑测试
pytest tests/ -q

# 环境自检（依赖 / 凭据位 / 台账，不回显凭据值）
python -m energy_detect.cli doctor

# 跑一批真实形态抄表样例（竖切快速通道），产出判定清单
python -m energy_detect.cli run-batch \
  --source tests/samples/meter-reading-2026-10.xlsx \
  --out out/verdicts.csv

# 校验产物：每行都带可点回的抄表源行号
head -3 out/verdicts.csv

# 导出异常清单 / 坏表挂账清单 / 月度报表（消费台账）
python -m energy_detect.cli export --kind anomaly --period 2026-10 --out-dir exports/

# 桌面主屏真实运行截图（满数据 / 空 / 错 / 加载 / 四档窗口尺寸 / 托盘角标）
python scripts/capture_ui_states.py
```

### 主命令速查

```bash
energy-detect run-batch --source <抄表文件> --out out/verdicts.csv   # 竖切快速通道：跑一批出判定清单
energy-detect doctor                                                  # 检查运行环境、依赖与凭据位
energy-detect export --kind anomaly|fault|monthly --period <YYYY-MM>  # 导出清单 / 报表（消费台账）
python -m energy_detect.ui.main_window                                # 启动桌面主屏（三栏 + 托盘常驻 + 跑批调度）
python -m energy_detect.cli --version                                 # 查版本
```

> 完整内核判定（画像 → 受限选型 → 多检测器共识 → 坏表分流 → 拒判 → 三态结论 → 核查单 → 确认派单 → ITSM 幂等写回）由桌面主屏 / 托盘的后台跑批（`scheduler.run_kernel_batch`）驱动；命令行 `run-batch` 是竖切快速通道，`export` 消费跑批落库的台账。

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `ENERGY_METER_TOKEN` | 无（必填） | 能源监测平台 REST 读接口的 Bearer token |
| `ENERGY_DB_DSN` | 无（必填） | 能源平台后台库只读连接串 |
| `ENERGY_DB_USER` / `ENERGY_DB_PASSWORD` | 无（必填） | 只读账号与口令 |
| `ITSM_TOKEN` / `ITSM_BASE_URL` | 无（必填） | ITSM 工单写回凭据与根地址 |
| `MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_MODEL` | 无 | 院内 OpenAI-compatible 模型端点 |
| `MODEL_TIMEOUT_S` / `MODEL_MAX_RETRIES` | `20` / `2` | 模型调用超时与重试 |
| 偏离阈值 `--threshold` | `0.30` | 偏离往期均值超过该比例列为待核查候选（经验推断，待动力科确认） |
| 最小历史期数 `--min-history` | `2` | 往期期数不足则判「不可判定」，不硬判 |

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `energy-detect run-batch` | 读一份抄表文件跑一批，落判定清单 | `--source` `--out` `--threshold` `--min-history` |
| `energy-detect doctor` | 检查运行环境与凭据位 | 无 |
| `energy-detect export` | 导出异常清单 / 坏表挂账清单 / 月度报表（消费台账，不重新判定） | `--kind anomaly\|fault\|monthly` `--period` `--out-dir` `--db` |
| `GET {energy_meter_base_url}/api/v1/meter-records` | 读能源监测平台分项读数 | `period` `building_code`；Bearer `ENERGY_METER_TOKEN` |
| `SELECT ... FROM v_energy_meter_reading` | 读能源平台后台库视图（只读） | `period` `building_code`；只读账号 |
| `POST {itsm_base_url}/api/v1/work-orders` | 写回核查单到院内 ITSM | `Idempotency-Key: sha256(meter_id\|period\|anomaly_type)`；Bearer `ITSM_TOKEN` |
| `GET {itsm_base_url}/api/v1/work-orders/{work_order_no}` | 读回执状态与巡检结论 | Bearer `ITSM_TOKEN` |

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 抄表文件编码既非 utf-8-sig 也非 gb18030 | 显式报错并指出文件名 | 不静默按 latin-1 读；请导出方转存 utf-8 后重投 |
| 抄表文件缺必需列 | 显式报错并列出缺哪几列、已识别哪几列 | 修表头后重投，不猜列 |
| 抄表表存在空值行 / 脏行 / 汇总行 | 该行进「被拒行」清单，带源行号与拒绝原因 | 不进台账；可在界面点回原表核对 |
| 倍率列缺失 | 按 1 参与计算，该条读数标 `metric_unset` | 界面提示该表计倍率待确认 |
| 往期期数不足 / 均值为 0 | 判「不可判定」，给出原因 | 不硬判成异常；补齐历史后自动重判 |
| 模型端点不可达 / 超时 / 返回不合协议 | 选型回落规则路由，归因回落固定模板 | 结果标「机器初判 · 待人工复核」，不自动派单 |
| ITSM 写回 5xx / 超时 | 指数退避重投，重试耗尽进本地待发队列 | 面板可见、可手动重发，不静默丢弃 |
| ITSM 写回 409 幂等命中 | 复用同一 `work_order_no` | 不产生第二张单 |

### 对接现有系统

| 方向 | 对端系统 | 协议 | 读 / 写 | 凭据位 |
|------|----------|------|---------|--------|
| 入站 | 能源监测平台 | HTTP REST/JSON | 读 | `ENERGY_METER_TOKEN`（环境变量） |
| 入站 | 抄表文件投递目录 | 文件投递（xlsx / csv，含 GB18030 与生僻字） | 读 | 无（共享目录读权限） |
| 入站 | 能源平台后台库 | 只读 SQL 视图 | 读 | `ENERGY_DB_DSN` / `ENERGY_DB_USER` / `ENERGY_DB_PASSWORD`（环境变量） |
| 出站 | 院内 ITSM 工单系统 | HTTP REST/JSON + `Idempotency-Key` | 写 | `ITSM_TOKEN`（环境变量） |

三条入站形态必须产出**同一个** `MeterReading` 结构（有逐字段一致性测试守着）；出站写回的请求体字段规范落 `docs/integration-spec.md`。测试层用的本地协议替身只出现在测试数据层，不是最终对接方式。

## 典型场景

### 场景 1：动力科能源岗月结后跑一批

1. 把本月抄表 xlsx 放进投递目录（或让常驻程序按调度自动拉取）。
2. 跑一批，得到按偏离幅度排序的待核查清单。
3. 逐条点确认，把确认过的核查单幂等写回 ITSM，拿回执号。

```bash
energy-detect run-batch \
  --source meter-inbox/2026-10/meter-reading-2026-10.xlsx \
  --out out/verdicts.csv
```

### 场景 2：巡检班拿着核查单去现场核查

1. 从待核查清单导出核查单（xlsx），每条带证据行与抄表源行号。
2. 到现场按行号翻抄表本，核对本期实测与往期基线。
3. 结论回写经验库；下一轮同类异常详情自动带出上次结论。

```bash
energy-detect export --kind anomaly --period 2026-10 --out-dir exports/
```

> `export` 子命令消费跑批落库的台账（异常清单 / 坏表挂账清单 / 月度报表，xlsx + csv 两版）；桌面派单面板经确认闸门幂等写回 ITSM。

### 场景 3：院办季度节能考核

1. 打开月度节能量核查报表，看本月核查进度与重点表计。
2. 对照坏表挂账清单，区分「查出来的用能偏高」与「表本身坏了」。
3. 报表只读，不参与判定，也不改变任何业务状态。

```bash
energy-detect export --kind monthly --period 2026-10 --out-dir exports/
```

> 月度报表只消费已确认判定与回执（不重新判定）；节能量估算标注口径与数据来源（基于偏离幅度与基线，估算非实测）。

## 输出样例

### 判定清单（out/verdicts.csv）

```csv
meter_id,building_code,dept_code,energy_type,unit,period,current_value,baseline_mean,baseline_periods,dev_ratio,dev_pct,direction,state,detector_name,threshold,source_row,evidence_rows,flags
E-M-201,门诊𬭸楼,门诊大厅,electric,kWh,2026-10,7500.00,5100.00,2026-08|2026-09,0.4706,47.06,high,异常候选,period-mean-deviation,0.30,16,3,
E-M-203,门诊𬭸楼,门诊大厅,electric,kWh,2026-10,1500.00,3050.00,2026-08|2026-09,-0.5082,-50.82,low,异常候选,period-mean-deviation,0.30,17,3,
E-L-101,住院部䶮楼,住院部一区,electric,kWh,2026-10,12100.00,11950.00,2026-08|2026-09,0.0126,1.26,high,正常,period-mean-deviation,0.30,8,0,metric_unset
```

### 终端输出

```text
读数 18 条（来源 tests/samples/meter-reading-2026-10.xlsx，编码 xlsx(utf-8-xml)）
被拒行 3 行
  第 22 行被拒：表底读数无法解析：'待核'
  第 23 行被拒：表底读数与本期用量均为空
  第 24 行被拒：汇总行，非明细读数
评估 9 块表计：异常候选 2 / 正常 2 / 不可判定 5
  [2026-10] E-M-201（门诊𬭸楼） 偏离 +47.1%（偏高） 实测 7500.0kWh / 往期均值 5100.0 依据源行 16
  [2026-10] E-M-203（门诊𬭸楼） 偏离 -50.8%（偏低） 实测 1500.0kWh / 往期均值 3050.0 依据源行 17
判定清单已写入 out/verdicts.csv（9 行）
```

### 截图

真实跑批会话与导出清单片段（由 `scripts/capture_cli_session.py` 渲染真实 stdout 与真实导出文件，非手写内容）：

![真实跑批会话](docs/screenshots/cli-run-batch.png)

![真实判定清单导出片段](docs/screenshots/verdicts-export.png)

## 概念 / 实测对照

### 视觉目标

界面分三栏，像一张摊开的交班本：左栏「本班异常」、中栏「详情与证据行」、右栏「已派单与回执」。中栏是主角——**这一条到底为什么算异常**，一眼看得见基线带、实测点、偏离方向箭头与贡献特征条。配色以青色为主色（`#0891B2`），语义四色区分正常 / 异常 / 待确认 / 拒判，字号阶梯与间距栅格见 `docs/DESIGN.md`。完整视觉目标卡见 `docs/concepts/`。

### 实测证据

以下均为**真实运行界面**截图（`scripts/capture_ui_states.py` 离屏渲染真实主窗口；数据是真实跑批产出——`run_kernel_batch` 消费 200 表计 × 12 期合成规模集（source=synthetic），非概念图、非设计稿、不连生产）：

**桌面主屏 · 满数据**（左栏异常队列有数据、中栏详情面板展开基线 vs 实测折线 + 贡献 z 分条 + 证据行、派单表单带出核查单字段）：

![主屏满数据 1440×900](docs/screenshots/ui-main-full-1440x900.png)

**四档窗口尺寸布局验证**（桌面形态目标 ≥1024，各档布局不塌）：

![主屏 1280×800](docs/screenshots/ui-main-full-1280x800.png)

![主屏 1920×1080](docs/screenshots/ui-main-full-1920x1080.png)

![主屏 1024×768](docs/screenshots/ui-main-full-1024x768.png)

**空态**（本轮没有待核查项 → 「去设置页检查数据源，或把本期抄表投进投递目录后重新跑批」行动文案，不是一句「暂无数据」）：

![主屏空态](docs/screenshots/ui-main-empty.png)

**错态 / 加载态**（真实状态组件 ErrorState / LoadingState，本地替身制造，不连生产）：

![错态](docs/screenshots/ui-state-error.png)

![加载态](docs/screenshots/ui-state-loading.png)

**托盘常驻角标**（TrayIcon 真实绘制的危险色数字角标，本轮 7 条待确认）：

![托盘角标](docs/screenshots/ui-tray-badge.png)

**命令行通道**（真实跑批会话与导出清单，`scripts/capture_cli_session.py` 渲染真实 stdout 与真实导出文件）：

![真实跑批会话](docs/screenshots/cli-run-batch.png)

![真实判定清单导出片段](docs/screenshots/verdicts-export.png)

> **诚实标注**：视觉目标（三栏桌面主屏）与实测证据的差距已消除——主屏已接真实判定数据（队列 / 详情 / 证据行 / 派单 / 回执 / 待发队列全部消费台账），截图来自真实跑批产出。仍诚实保留两点：① 本产品是**院内 Windows 桌面办公机**形态（spec.md 部署节），有意义视口是 ≥1024 桌面尺寸，UI_BASELINE 第九节的 768/390 移动视口不在本产品设计目标内（桌面工作台不做响应式移动布局）；② 异常**形态标签精化**（anomaly_type）有 12/63 金标准用例与标注形态标签不一致——spike/step/drift 在期间级短噪声序列上难分，已逐条记录在 `reports/gold-matrix.md`「异常形态精化不一致」专节；outcome 级判定（precision 1.0 / recall 1.0 / 拒判率 27%）不受影响，归因在 deviation 词表下仍给出候选原因供人工复核。

## 架构与数据流

```
        能源监测平台 REST          抄表文件投递            能源平台后台库视图
      (ENERGY_METER_TOKEN)      (xlsx / csv / GB18030)      (只读 SQL 视图)
              │                        │                            │
              └────────────┬───────────┴────────────┬───────────────┘
                           ▼                        ▼
                  ┌─────────────────────────────────────┐
                  │  ingest/  三路归一化为 MeterReading   │  ← 同一内部结构
                  │  （逐字段一致性 conformance 测试守着） │
                  └──────────────────┬──────────────────┘
                                     ▼
                  ┌─────────────────────────────────────┐
                  │  engine/  画像 → 选型 → 执行 → 解释    │
                  │  基线=该表计自身历史；换表点分段       │
                  │  形态分类 → 坏表二分 → 拒判语义       │
                  └──────────────────┬──────────────────┘
                                     ▼
                  ┌─────────────────────────────────────┐
                  │  verdict/  三态结论 + 核查单结构化生成  │
                  └──────────────────┬──────────────────┘
                                     ▼
                  ┌─────────────────────────────────────┐
                  │  closure/  人工确认闸门 → ITSM 幂等写回  │
                  │  回执同步 → 巡检结论回流经验库          │
                  └──────────────────┬──────────────────┘
                                     ▼
                     核查单 / 待核查队列 / 回执台账 / 月度报表
```

### 关键不变量

- **幂等键**：`sha256(meter_id|period|anomaly_type)`，同键重投返回同一 `work_order_no`，不产生第二张单。
- **模型输出不推进状态**：模型只产出待核查候选与「疑似 / 候选原因」措辞，不得直接判定异常、不得写台账、不得派单。
- **确认前零外发**：待核查 → 已派单必须由人点确认，确认闸门在客户端层拦截。
- **失败不静默改数据**：接口失败、编码错误、缺列、部分成功一律显式报错并留审计，部分数据绝不写成完整批次。
- **状态迁移校验**：7 态状态机拒绝非法迁移（如已结案 → 待核查），被拒迁移留审计。
- **拒判优先于硬判**：历史不足 / 缺失率超阈 / 口径不明 / 实体未绑定一律判「不可判定」。

## 安全与合规边界

- 只读能源监测平台与能源平台后台库；只写院内 ITSM 工单，不触碰 HIS / EMR / 医保 / 病案。
- 不落患者可识别明细：本产品只处理分项计量数据。
- 模型输出仅为待核查候选，不给诊断、不断言「故障确诊」，措辞限「疑似 / 候选原因 / 建议核查」。
- 凭据全部从环境变量读，`.env.example` 只给占位值；代码与测试里不得出现真实凭据。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 全量测试 | `pytest tests/ -q` | 全部通过（0 failed），覆盖取数/引擎/判定/闭环/报表/UI/可观测性/端到端 |
| 金标准对拍 | `pytest tests/test_kernel.py -q` | 17 passed；63 例人工标注混淆矩阵 **precision 1.0 ≥ 0.90 / recall 1.0 ≥ 0.60 / 拒判率 27% ≥ 5%**，误报漏报逐条可点回 case_id 与源行号（`reports/gold-matrix.*`） |
| 端到端跑批（完整内核） | `python scripts/bench_run.py --mode stress` | 200 表计 × 12 期整批分钟级完成并写库（`reports/perf.md`，含机器配置与 P95 对比） |
| 竖切跑批（快速通道） | `python -m energy_detect.cli run-batch --source tests/samples/meter-reading-2026-10.xlsx --out out/verdicts.csv` | 产出判定清单，每行带可点回的 source_row |
| 判定可点回原表 | `pytest tests/test_vertical_slice.py -q` | 12 passed；source_row 与抄表原表行号逐条相等 |
| GB18030 生僻字 | `pytest tests/test_vertical_slice.py -q -k gb18030` | xlsx 与 GB18030 csv 产出同一结构读数 |
| 三入站一致性 | `pytest tests/test_conformance.py -q` | 文件/SQL/HTTP 三条 adapter 对同一样例逐字段相等 |
| 确认前零外发 | `pytest tests/test_confirm_gate.py tests/test_e2e_dispatch.py -q` | 未确认派单被拦截且外发桩零调用；确认后恰好一次 |
| ITSM 幂等写回 | `pytest tests/test_itsm_client.py -q` | 同键重投返回同一回执号、不产生第二张单；409/422/5xx 语义正确 |
| 导出 | `python -m energy_detect.cli export --kind anomaly --period 2026-10 --out-dir exports/` | 产出异常/坏表/月度清单（xlsx + csv），重复导出内容一致 |
| 环境自检 | `python -m energy_detect.cli doctor` | 依赖/凭据位/台账自检通过（不回显凭据值） |
| UI 审计 | `python ../cf_ui_ref.py --audit .` | 0 error（令牌先行 / 七态 / 零 emoji / 焦点环） |

## 项目结构

```
energy-anomaly-detect/
├── src/energy_detect/
│   ├── __init__.py              # 包说明与版本号
│   ├── models.py                # 内部数据模型（MeterReading / Verdict / EvidenceRow /
│   │                            #   MeterChange / BuildingSchedule / PastConclusion /
│   │                            #   Ticket / Receipt / AuditRecord）
│   ├── config.py                # 配置与凭据读取（凭据一律环境变量，缺失显式报错；
│   │                            #   config.toml 只放非密钥的路径/阈值/调度/对端地址）
│   ├── ledger.py                # SQLite 台账：九表 + pending_send + batch_run，
│   │                            #   版本迁移、(meter_id, period) 索引、业务键 upsert 仓储
│   ├── observability.py         # 结构化日志（JSON 行）+ 错误码表 + 运行摘要 RunSummary
│   ├── scheduler.py             # 后台批处理：run_kernel_batch / 单写者锁 / 崩溃恢复 /
│   │                            #   BatchScheduler（月结日 + 手动 + worker 线程）
│   ├── cli.py                   # 命令行运维通道（run-batch 竖切 / doctor 自检 / export 导出）
│   ├── batch.py                 # 竖切跑批编排（读数 → 分组 → 基线偏离 → 判定清单落盘）
│   ├── ingest/                  # 入站取数层（三条形态归一为同一 MeterReading）
│   │   ├── base.py              #   adapter 协议 + 统一异常语义（11 类稳定 error_code）
│   │   ├── mapping.py           #   共享字段映射与强转（conformance 由构造保证）
│   │   ├── file_adapter.py      #   抄表文件投递（两行表头/合并单元格/GB18030/脏行/倍率缺失）
│   │   ├── sql_adapter.py       #   只读 SQL 视图（连不上/无权限/视图改名/VARCHAR 强转/编码回退）
│   │   ├── http_adapter.py      #   能源平台 REST（分页 checkpoint/401/404/429/5xx/超时/部分成功）
│   │   └── conformance.py       #   三 adapter 逐字段一致性 diff
│   ├── reference/               # 院内台账导入器
│   │   └── ledger_importer.py   #   换表/作息/往次结论文件投递导入（upsert + 审计留痕）
│   ├── engine/                  # 检测引擎
│   │   ├── profile.py           #   表计画像（粒度/缺失率/季节性/可用历史/量纲，data_type 显式）
│   │   ├── baseline.py          #   季节性·作息分桶基线 + 换表点分段 + 偏离计算
│   │   ├── binding.py           #   实体绑定（唯一键/一表多号拒判）+ 倍率校验 + 换表阶跃
│   │   ├── windows.py           #   滑窗管线 + 窗口分回院内三元组（对照源 _ts_utils 语义）
│   │   ├── kb.py / kb_data.json #   自建最小检测器知识库（院内离线环境不依赖外部分发库，条目 + 路由规则）
│   │   ├── planning.py          #   受限候选集选型 + 越界即拒 + 优先级轴 + 禁用清单
│   │   ├── detectors.py         #   五检测器（kshape/matrix_profile/spectral_residual/iforest/ecod）
│   │   │                        #   + 种子纪律 + 逐检测器 try/except
│   │   ├── explain.py           #   逐条解释（贡献特征 + 方向 + 证据行可点回源行号）
│   │   ├── shapes.py            #   异常形态分类器（阶跃/漂移/恒值/尖峰/离群团）+ 选型偏好
│   │   ├── consensus.py         #   多检测器投票共识 + 计划自审 + 污染度回调
│   │   └── quality.py           #   三指标质量门控（separation/agreement/stability）
│   ├── gateway/                 # 模型网关（ai_role=core，单一 OpenAI-compatible）
│   │   ├── model_gateway.py     #   complete/complete_json + 超时退避 + 可审计调用元数据
│   │   └── fallback.py          #   选型回落规则路由 + 归因回落固定模板 + 不自动派单
│   ├── verdict/                 # 判定分流层
│   │   ├── meter_fault.py       #   坏表二分（恒值/零值率/跳变/倍率错配/换表阶跃）→ 挂账
│   │   ├── abstain.py           #   拒判语义（基线不足/缺失超阈/口径不明/实体未绑定）
│   │   ├── attribution.py       #   领域归因翻译（≤3 候选原因 + next_checks，受限候选集内）
│   │   ├── kernel.py            #   判定内核（组装全链 + 金标准对拍 + 判定审计）
│   │   ├── ticket.py            #   核查单结构化生成（字段与输出闭环规范逐字对齐）
│   │   └── baseline_threshold.py#   阈值法基线（院内现有做法参照，供对比报告）
│   ├── closure/                 # 闭环层
│   │   ├── state.py             #   7 态状态机（非法迁移拒绝 + 审计留痕）
│   │   ├── confirm.py           #   人工确认闸门（确认前零外发）
│   │   ├── itsm_client.py       #   ITSM 幂等写回客户端（Idempotency-Key + 退避重投 + 待发队列）
│   │   ├── experience.py        #   经验库回写 + 往次结论带出
│   │   └── receipts.py          #   从 ITSM 读回巡检结论（状态推进仍由人在 ITSM 内完成）
│   ├── reporting/               # 单据与报表
│   │   ├── ledger_export.py     #   异常清单 + 坏表挂账清单导出（xlsx/csv）
│   │   └── monthly_report.py    #   月度节能量核查报表（院办只读知会）
│   └── ui/                      # 桌面界面层（PySide6）
│       ├── theme.py             #   设计令牌加载与 QSS 注入（颜色/字号/间距唯一来源）
│       ├── icons.py / icons_rc.py / assets/icons/  # Material Symbols 静态子集（禁 emoji）
│       ├── widgets.py           #   状态徽标 / 空态 / 错态 / 加载态 / Toast / 卡片容器
│       ├── queue_table.py       #   异常队列表（模型 + 真实 delegate + 分页 + 排序 + 空态）
│       ├── detail_panel.py      #   详情面板（基线折线 + 方向箭头 + 贡献 z 分条 + 证据行表）
│       ├── dispatch_panel.py    #   派单与回执（表单 + 确认闸门 + 回执历史 + 待发队列）
│       ├── tray.py              #   托盘常驻（气泡「本轮 N 条待确认」+ 角标 + 右键菜单）
│       └── main_window.py       #   主窗口（三栏工作台 + 业务接线 + 桌面入口）
├── design-system/
│   ├── tokens.json              # 设计令牌（主色 / 语义四色 / 字号阶梯 / 间距 / 动效 / 焦点环）
│   ├── theme.qss                # QSS 模板：只写令牌占位符，无裸色值
│   └── seed/                    # 生成器原始种子（已弃用，仅作溯源）
├── tests/
│   ├── gold/                    # 金标准夹具（63 例人工标注，参与通过判定）
│   ├── stress/                  # 注入型压力集（脚本生成，不入库，不参与通过判定）
│   ├── samples/                 # 真实形态抄表样例（xlsx + GB18030 csv）+ conformance 三形态夹具
│   └── test_*.py                # 45 个测试文件（取数/引擎/判定/闭环/报表/UI/可观测性/端到端）
├── scripts/
│   ├── make_sample_workbook.py  # 生成真实形态抄表样例（幂等）
│   ├── gen_scale_dataset.py     # 合成 200 表计 × 12 期规模数据（source=synthetic）
│   ├── fetch_public_dataset.py  # 公开数据集获取（断网降级到本地缓存）
│   ├── make_conformance_sample.py # 生成三 adapter conformance 夹具
│   ├── bench_run.py             # benchmark + 压测实测脚本（报告唯一生成器）
│   ├── bench_manual.md          # 人工翻查基线动作清单
│   ├── make_baseline_compare.py # 阈值法基线对比报告生成
│   ├── capture_cli_session.py   # 真实跑批会话渲染成实测截图
│   ├── capture_ui_skeleton.py   # 主屏灰度骨架截图（task 3 产物，留作溯源）
│   ├── capture_ui_states.py     # 主屏满数据/空/错/加载/托盘真实运行截图
│   └── gen_icons.py             # 生成静态 SVG 图标子集与 .qrc 清单
├── reports/                     # gold-matrix.* / baseline-compare.md / benchmark.md / perf.md
├── docs/
│   ├── DESIGN.md                # 设计系统说明（令牌语义表 / 控件覆盖 / 已知偏离）
│   ├── integration-spec.md      # 三入站 + 一出站正式对接规范（路径/字段/错误码/凭据位）
│   ├── concepts/                # 视觉目标卡（结构化）
│   └── screenshots/             # 真实运行截图
├── out/                         # 跑批产物（运行时生成，不入库）
├── pyproject.toml               # 打包与依赖
├── requirements.txt             # 依赖清单
├── config.toml                  # 非密钥配置（路径/阈值/调度/对端/优先级轴）
├── .env.example                 # 凭据占位模板（只给占位值）
├── LICENSE / NOTICE             # 许可与源项目声明
└── README.md / README_EN.md     # 中文产品说明 / 英文摘要
```

> 后续模块（判定内核 `verdict/`、模型网关 `gateway/`、闭环写回 `closure/`、
> 报表 `reporting/`、院内台账 `reference/`、金标准 `tests/gold/`、
> 压力集 `tests/stress/`）在各自对应的 task 里写入真实代码时创建，
> 不提前留空目录。

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)