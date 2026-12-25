# 对接接口规范（integration-spec.md）

> 分项用能异常检测系统 · 三条入站 + 一条出站 + 模型网关的正式协议、字段规范、
> 错误码语义与凭据位。本文档由 id 9（模型网关）与 id 20（院内台账导入器）本轮
> 写全；id 37 / id 40 落地真实外发链路后只作补充，不改动已定稿的字段规范。

## 0. 总则与验收边界

### 0.1 凭据纪律

凭据一律从**环境变量**读取（读取实现：`src/energy_detect/config.py`），禁止写入
代码、`config.toml` 或本文档；缺失时程序显式报错并点名缺失变量，不静默使用默认值。
占位模板见 `.env.example`（只含 `<占位>` 形式）。

| 环境变量 | 用途 | 方向 | 读取位置 |
|---|---|---|---|
| `ENERGY_METER_TOKEN` | 能源监测平台 REST 只读 token | 入站读 | `config.load_credentials` |
| `ITSM_TOKEN` | 院内 ITSM 工单写回 token（仅写工单权限） | 出站写 | `config.load_credentials` |
| `ENERGY_DB_DSN` / `ENERGY_DB_USER` / `ENERGY_DB_PASSWORD` | 能源平台后台库只读账号 | 入站读 | `config.load_credentials` |
| `MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_MODEL` / `MODEL_TIMEOUT_S` / `MODEL_MAX_RETRIES` | 模型网关（OpenAI-compatible） | 模型调用 | `config.load_model_settings` |

### 0.2 真实实现 / 验证替身 / 尚未实连（验收边界声明）

| 类别 | 内容 |
|---|---|
| **真实协议实现（产品代码）** | 文件投递解析（openpyxl / csv，§1）；模型网关出站调用（`httpx.Client` 真实 POST，§5）；台账 SQLite 写入（§1.2） |
| **验证替身（仅测试层，不是产品边界）** | `pytest_httpserver` 本地协议替身模拟模型端点（`tests/test_model_gateway.py`）；`tmp_path` SQLite 模拟台账库（全部测试文件）。替身只出现在测试数据层，产品代码不感知 |
| **规范已定稿、客户端实现排期在后** | 只读 SQL 视图 adapter（§2，id 17）；能源平台 HTTP adapter（§3，id 18）；ITSM 幂等写回客户端（§4，id 37） |
| **真实端点尚未实连** | 院内 ITSM、能源监测平台 REST、能源平台后台库、模型端点均为**内网部署，本轮无真实凭据**；本文档定稿协议与字段规范并以替身验收，待院内下发凭据后按本文档实连复验 |

---

## 1. 入站 A：文件投递（读）

动力科月度抄表与院内台账走同一条文件通道：共享目录落文件 → 桌面程序按调度扫描
投递目录（或手动触发）。两条子通道：

### 1.1 抄表读数文件

- **路径**：`{用户数据目录}/meter-inbox/<期间>/*.xlsx | *.csv`（目录名可经
  `config.toml [paths].inbox_dir` 调整）；支持 `.xlsx` / `.xlsm` / `.csv`。
- **字段（统一产出 `MeterReading` 结构）**：`meter_id`（权威表计编号）、
  `building_code`、`dept_code`、`energy_type`（electric|water|steam）、
  `unit`（kWh|m3|t）、`read_ts`（ISO8601 带院内时区 +08:00）、`cum_value`（累计表底）、
  `period_value`（本期用量）、`multiplier`（倍率，默认 1）、`meter_model`、
  `status`（normal|fault|stopped）、`source_row`（源表行号，1 起，可点回原表）。
- **真实形态处置**：表头跨两行时合并列名；楼栋分组纵向合并单元格向下填充；
  单位混用归一；倍率列缺失按 1 并在该条读数标 `metric_unset`；同表计分表行与
  汇总行并存时只保留明细行；空值行与无法解析的行进 `rejected_rows`（带
  `source_row` 与拒绝原因），不进读数。
- **编码**：csv 先试 `utf-8-sig` 再试 `gb18030`（生僻字楼栋名）；两者都失败显式
  报错并指出文件名，**绝不静默按 latin-1 读**。
- **错误语义**：缺必需列 → 显式报错点名缺哪些列与已识别列；编码不可识别 → 显式
  报错。任何失败分支不把部分数据当完整批次写入台账。
- **实现状态**：真实实现（`src/energy_detect/ingest/file_adapter.py`）；文件解析
  不依赖外部端点，无需替身。

### 1.2 院内台账文件（换表倍率 / 楼栋作息 / 往次结论）

- **路径**：`{用户数据目录}/ledger-inbox/`（`config.toml [paths].ledger_dir`）；
  xlsx 多 sheet 或按表分 csv。
- **sheet / 表种与字段**：

  | 表种 | sheet 名（含别名） | 字段 | 必需列 | upsert 业务键 |
  |---|---|---|---|---|
  | 换表记录 | `换表记录` / `换表台账` / `meter_change` | `meter_id` `old_meter_no` `new_meter_no` `change_date` `multiplier_before` `multiplier_after` `reason` | meter_id、change_date、multiplier_before、multiplier_after | `meter_id + change_date` |
  | 楼栋作息 | `楼栋作息` / `作息台账` / `building_schedule` | `building_code` `day_type`（workday\|weekend\|holiday）`window_start` `window_end` `label` | building_code、day_type、window_start、window_end | `building_code + day_type + window_start` |
  | 往次结论 | `往次结论` / `核查结论` / `past_conclusion` | `meter_id` `anomaly_type` `window_start` `conclusion` `checked_by` `checked_at` `work_order_no` | 除 work_order_no 外全部 | `meter_id + anomaly_type + window_start` |

- **处置口径**：缺必需列显式报错点名缺哪些列（报错前不写任何行）；编码探测同
  §1.1；**日期格式混用**（`2026-10-01` 与 `2026/10/1` 并存，另接受 Excel 日期单元
  格与序列号）统一解析为 +08:00 零时 `datetime`；**楼栋名前后空格 strip 归一**；
  `window_start` / `window_end` 归一为补零 `HH:MM`（避免 `9:00` 与 `09:00` 被当成
  两个窗口）；日类型中英文别名（工作日/周末/节假日）归一。
- **重复行 upsert 与审计**：按业务键 upsert（仓储方法在 `ledger.py`）；**每次
  upsert 写审计**——首次插入 action `ledger_insert`，覆盖更新 action
  `ledger_upsert`；detail 含 `before`（旧值，首次为 null）/ `after`（新值）/
  `file`（来源文件名）/ `row`（源行号）/ `table`。
- **实现状态**：真实实现（`src/energy_detect/reference/ledger_importer.py`，id 20）；
  验收测试 `tests/test_reference_ledger.py`（xlsx + csv 两版、缺列、日期混用、
  空格归一、upsert 审计留痕）。往次结论的**主**来源是 id 38 巡检结论回写，文件
  导入仅为补录通道。

---

## 2. 入站 B：只读 SQL 视图（读）

对端是院内能源监测平台后台库（Oracle / MySQL），**只读账号、只 SELECT**，产品代码
中不出现任何 DDL/DML。

- **查询**：`SELECT … FROM v_energy_meter_reading WHERE period=:p AND building_code=:c`。
  视图名可经 `config.toml [integration].meter_view` 配置（默认 `v_energy_meter_reading`）。
- **字段映射**：视图列 → `MeterReading` 同名字段；`cum_value` / `period_value` 以
  VARCHAR 入库时做安全强转，非法值进 `rejected_rows` 并带源行标识，不静默置 0。
- **凭据位**：`ENERGY_DB_DSN` / `ENERGY_DB_USER` / `ENERGY_DB_PASSWORD`（只读账号）。
- **失败语义**：
  - 连不上 → 显式报错，**只显示 DSN 的 host 名，不打印密码**；
  - 只读账号无 SELECT 权限 → `PermissionDenied`，提示「只读账号缺 SELECT 权限，
    请信息科授予视图读权限」；
  - 视图改名 → `ViewNotFound`，同时给出本轮期望视图名与实际报错中的名字，供信息科对照；
  - 库编码非 UTF-8 → 按驱动返回的原始字节解码，失败时 latin-1 回退并在该批次标
    `encoding_fallback`。
- **实现状态**：协议与字段规范本轮定稿；adapter 实现排期 id 17。**真实端点尚未
  实连**（院内后台库为内网部署，本轮无真实凭据），验收用本地替身库（仅测试层）。

---

## 3. 入站 C：能源平台 HTTP REST（读）

- **协议**：`GET {energy_meter_base_url}/api/v1/meter-records?period=&building_code=`，
  `period` 与 `building_code` 必填；基地址来自 `config.toml [integration]`
  `.energy_meter_base_url`（可被环境变量 `ENERGY_METER_BASE_URL` 覆盖）。
- **认证**：Header `Authorization: Bearer {ENERGY_METER_TOKEN}`。
- **分页**：按 `page` / `cursor` 游标循环拉取；每页落 checkpoint（最后成功游标 +
  累计条数），中途断可从 checkpoint **断点续跑**，不重复不漏。
- **产出**：解析 JSON 为与 §1.1 同构的 `MeterReading`（三路一致性要求：同一份样例
  走三条入站通道产出逐字段相等的结构，conformance 测试 id 19 守住）。
- **错误码语义**：

  | 状态 / 情形 | 错误码 | 处置 |
  |---|---|---|
  | 401 / 403 | `TokenExpired` | 显式报错「ENERGY_METER_TOKEN 已过期，去设置页更新凭据」，不重试 |
  | 404 | `PeriodNotSettled` | 显式报错「该期间未结算」 |
  | 429 | `RateLimited` | 按响应 `Retry-After` 退避后重试 |
  | 5xx | `PartialResult`（重试耗尽） | 指数退避重试上限后报错，返回已取回部分 + 部分成功标记 |
  | 超时 | 同 5xx | 同上；分页中断可续跑 |
  | 部分成功 | — | **绝不把部分数据当完整批次写入台账** |

- **实现状态**：协议与错误码语义本轮定稿；adapter 实现排期 id 18。**真实端点尚未
  实连**（能源监测平台为内网部署，本轮无真实凭据），验收用 `pytest_httpserver`
  本地协议替身（仅测试层）。

---

## 4. 出站：院内 ITSM 工单写回（写，唯一产生真实业务状态的通道）

- **协议**：`POST {itsm_base_url}/api/v1/work-orders`；基地址来自
  `config.toml [integration].itsm_base_url`（可被环境变量 `ITSM_BASE_URL` 覆盖）。
- **认证**：Header `Authorization: Bearer {ITSM_TOKEN}`。
- **幂等键**：Header `Idempotency-Key: sha256(meter_id|period|anomaly_type)`
  （六十四位小写十六进制摘要；同键重投不产生第二张单）。
- **body 字段（与 `spec.md`「输出闭环」逐字对齐）**：

  | 字段 | 类型 | 说明 |
  |---|---|---|
  | `title` | str | 核查单标题 |
  | `building_code` / `dept_code` / `meter_id` / `period` | str | 实体与期间 |
  | `energy_type` | str | electric\|water\|steam |
  | `window_start` / `window_end` | str | 异常窗口起止 |
  | `dev_ratio` | float | 偏离幅度 |
  | `direction` | str | high\|low（偏高/偏低） |
  | `anomaly_type` | str | 异常形态/类型 |
  | `hypothesis` | str[] | 候选原因（≤3 类，只给「疑似/候选」，不给定性结论） |
  | `next_checks` | str[] | 下一步取证动作 |
  | `evidence_rows` | object[] | `{ts, value, baseline, z, source_row}`，可点回抄表源行 |
  | `detector_plan` | object | `{detector_name, contamination, source}` 检测计划留痕 |
  | `reported_by` / `reported_at` | str | 报告人与报告时间 |

- **回执**：`{"work_order_no", "status"}` → 回执号、幂等键与本次请求全文落本地
  SQLite 台账（`receipt` 表，幂等键唯一），可按 `(meter_id, period)` 反查完整派单记录。
- **错误码语义**：

  | 状态 / 情形 | 处置 |
  |---|---|
  | 409 | 幂等命中：按**同一回执号**处理，不产生第二张单 |
  | 422 | 字段不合规：显式报错并指出不合格字段，不重试 |
  | 5xx / 超时 | 指数退避重投；重试耗尽进本地**待发队列**（人工可见、可手动重发） |

- **责任边界**：写回只发生在「已派单」这一步，且**必须人工确认闸门（id 36）先过**；
  「已核查 / 已结案」永远由巡检班在 ITSM 内人工完成，本产品只读回执（id 39），
  不自动推进状态。降级（fallback）产出的候选带 `dispatchable=False`，客户端层
  拦截，不得外发。
- **实现状态**：协议与字段规范本轮定稿；幂等写回客户端**已落地**
  （`src/energy_detect/closure/itsm_client.py`，id 37：Idempotency-Key 可复算、
  409 同回执号、422 指出不合格字段不重试、5xx/超时退避重投耗尽进 pending_send
  待发队列可手动重发、回执与请求全文落库）；真实外发链路验收**已通过**
  （`tests/test_e2e_dispatch.py`，id 40：常态→待核查→人工确认→写回成功，
  请求体与字段规范逐字段一致、回执号落库、重复投递不产生第二张单、源码无
  硬编码凭据）。**真实端点尚未实连**（院内 ITSM 为内网部署，本轮无真实凭据），
  验收用 `pytest_httpserver` 本地协议替身（仅测试层，不改变产品代码的协议
  形态——产品代码经 httpx.Client 真实出站）。

---

## 5. 模型网关（OpenAI-compatible，ai_role = core）

单一 `ModelGateway`（`src/energy_detect/gateway/model_gateway.py`，id 9）：业务层
只依赖 `complete(prompt) -> str` 与 `complete_json(prompt, schema) -> dict` 两个
业务方法，不直接耦合厂商 SDK；院内端点、本地模型、公有云共用同一配置面。

- **协议**：`POST {MODEL_BASE_URL}/v1/chat/completions`（OpenAI-compatible）。
- **Header**：`Authorization: Bearer {MODEL_API_KEY}`、`Content-Type: application/json`。
- **请求体**：`model` / `messages`（`[{"role": "user", "content": prompt}]`）/
  `temperature`；`complete_json` 时另含 `response_format: {"type": "json_object"}`。
- **响应解析**：取 `choices[0].message.content`；缺失或类型非法 → `ModelError`。
- **结构化校验**：`complete_json` 按传入 schema 做最小校验（`required` 键存在 +
  类型匹配，类型枚举 `str/int/float/bool/list/dict/object`，自实现校验器不引
  jsonschema 包）；校验失败抛 `SchemaValidationError`，**显式报错而不猜测填充**。
- **超时与错误语义**：

  | 情形 | 行为 |
  |---|---|
  | timeout / 连接失败 | 指数退避重试（间隔 `retry_base_s × 2^n`，默认 0.5s 起，构造参数可注入），`MODEL_MAX_RETRIES` 次后仍失败抛 `ModelUnavailable` |
  | 4xx | 立即抛 `ModelError`，**不重试**（凭据/请求体问题，重试只会重复失败） |
  | 5xx | 重试后仍失败抛 `ModelUnavailable` |

- **配置**：`MODEL_BASE_URL` / `MODEL_API_KEY` / `MODEL_MODEL` / `MODEL_TIMEOUT_S` /
  `MODEL_MAX_RETRIES` 全部从环境变量读（`config.load_model_settings`），构造参数可
  显式注入覆盖（测试用）。
- **可审计调用元数据**：每次调用（含失败）经 `ledger.record_model_call` 落库
  `model / base_url_host / latency_ms / prompt_sha256 / response_sha256 / schema_ok /
  error_code / fallback_used`（`model_call` 表）；**不落业务明细全文**——库里只有
  prompt 与响应的 sha256 摘要。
- **降级路径**（`src/energy_detect/gateway/fallback.py`，id 25）：选型降级 = 规则
  路由（KB 默认序，`source='kb_default'`），标 `routing_mode='rule-fallback'`；
  归因降级 = 固定归因模板（按 `anomaly_type × direction` 查表，只给候选方向不给
  定性结论），标 `attribution_mode='template-fallback'`；模型选型越出候选集 →
  越界即拒并回落（`error_code='ROUTING_OUT_OF_BOUNDS'`）。任何降级写审计
  （action `model_fallback`，detail 含原 `error_code`）且 `model_call.fallback_used=1`；
  降级结果带 `machine_preliminary=True` 与 `dispatchable=False`，**不得触发派单**，
  措辞统一「机器初判 · 待人工复核」。
- **实现状态**：真实实现（`httpx.Client` 真实出站调用）；验收用 `pytest_httpserver`
  本地协议替身（`tests/test_model_gateway.py`，仅测试层）。**真实模型端点尚未实连**
  （院内 OpenAI-compatible 端点为内网部署，本轮无真实凭据）。

---

## 6. 一致性要求

同一份脱敏样例分别经文件投递（§1.1）、只读 SQL 视图（§2）、能源平台 HTTP（§3）
三条路进来，必须产出逐字段相等的 `MeterReading` 结构；差异要能逐字段指出
（conformance 测试 id 19）。院内台账（§1.2）三表与判定引擎的消费关系：换表点决定
基线分段（跨段不比对）、作息决定分桶基线、往次结论在下一轮同类异常详情中自动带出。