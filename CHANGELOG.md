# 变更记录

## v4.0.0 — 2026-11-25

### 新增量化中间层与行情侧，README 重写

Excel 侧（v3.x）解决「怎么把数字填对」；这一版解决「数字填对之后，凭什么说它变差」。

**量化中间层 `quant/`（只用标准库）**

- SQLite 三层：维度（`dim_project` / `dim_calendar`）、事实（日×项目 / 日×原因 / 语言×版本）、
  审计（`recon` 对账、`run_log` 批次）
- 显式日历：工作日没数据是异常、周末没数据是正常，缺口进质量闸门
- 声明式指标：`metrics.yaml` 加几行就多一个指标；表达式引擎支持 `Ref / Mean / Slope / Rank / Std`
- 判断：95% Wilson 区间判「持平/改善/恶化」、中位数+MAD 的稳健 z、CUSUM 变点
- 归因：shift-share 双重分解（整体效应 + 结构效应），不显著时**拒绝分解**
- 质量闸门：`error` 阻断结论（对账不一致、计数不守恒），`warn` 只提示
- 前视自检 `verify`：往分析函数里注入「偷看未来」的 bug，验证自检本身抓得住
- 三种出口：单文件看板 / Markdown 简报 / 机器可读 JSON

**行情侧：同一套管道的第二个数据源**

- `quant/sources/`：代码归一、字段归一、涨跌幅百分数口径、盘中 `is_final`、`(date,symbol)` 幂等 upsert
- 6 项数据检查：OHLC 自洽、涨跌幅一致（error）；零成交、日历缺口、数据滞后、盘中（warn）
- 红涨绿跌（A 股习惯）；指数排在个股前面

**工具（不进主包，主包仍零第三方依赖）**

- `tools/fetch_opensource.py`：akshare / baostock → 统一 CSV
- `tools/parity.py`：换源闸门。判词分「完全一致 / 复权口径差异 / 原始数据不同」三种，
  用涨跌幅 + 近 20 日窗口区分「复权基准不同」和「数据真的不一样」
- `tools/selftest_sources.py`：12 家上市公司 × 5 个板块 × 4 个源的可用性/速度自测
- `tools/make_demo.py`：脱敏示例数据 → 可截图的看板（README 截图即来自此）

**修掉的静默 bug（都会让结论错、但不报错）**

| 缺陷 | 表现 | 修复 |
|---|---|---|
| 成交量单位差 100 倍 | 东财返回「手」，其余源「股」；量比看不出来，换手率/资金流全错 | 适配层统一 ×100 并迁移库内 2408 行 |
| 盘中 K 线被当收盘价 | CSV 导入时 `is_final` 写死为 1，上午和下午跑出不同结论 | 保留 CSV 里的 `is_final`，无该列才按收盘时刻推断 |
| 报告日混排 | 用 `MAX(date)` 取日期，导致指数是今天、个股是昨天，涨跌家数 3:9 变 6:6 | 改用「多数标的都有数据」的交易日历，滞后标的单独标注并排除 |
| 滞后天数算成负数 | 标的比市场日历新时 `gap<0`，判成「落后 -1 天」 | 只有 `gap>0` 才判滞后 |
| 比对表头错位 | 中文按 1 字符、实际占 2 终端宽度，表头与数据行对不齐 | 按 East Asian Width 计算显示宽度 |
| 默认数据目录写死个人路径 | 换机器直接跑不起来 | 环境变量 → `config.yaml` → 仓库内 `输出/` |

**文档与测试**

- README 重写：解决什么问题 / 能力清单 / 适配哪些 AI 工具 / 4 张运行截图
- 新增 `docs/quant-layer.md`、`docs/opensource-sources.md`
- 测试：184 项断言（Excel 70 / 量化 68 / 行情 46），全部离线可跑

## v3.1.0 — 2026-10-22

### 规模基准（10 / 100 / 1000 个数据集）发现并修复的 5 个真实缺陷

基准的字段结构取自公开数据集（Lending Club、UCI 信用卡欺诈、SEC 财报数据集、
UCI AI4I 2020、OEE 产线、设备遥测），结果见 `bench/report.md`。

| 缺陷 | 表现 | 修复 |
|---|---|---|
| **取值大小写敏感** | `Fully Paid` / `Ok` 与配置里的 `fully paid` / `ok` 对不上，整列被判「无法识别」；10 个数据集就错 13 项 | `norm()` 加 `casefold()`，标签与取值统一忽略大小写 |
| **显式配置被字典覆盖** | `ai4i` 的 `Type` 列被字段字典当成 `task_type`，用户显式配的「业务线」被挤掉，两个项目全为 0 | 字段匹配改两轮：先用配置里写明的别名，未命中的角色才退字典 |
| **单个坏数据集拖垮整批** | `sec_num` 没有结果列，读表头时抛错，整批中断 | bronze 单文件隔离：跳过并记入 `silver.files_match_contract`（warn），不再中断 |
| **warn 也阻断** | severity=warn 的校验被当成 error 抛异常 | 只有 `severity=error` 才阻断 |
| **同一文件读两遍** | ingest 与 clean 各读一次，文件多时 I/O 翻倍 | bronze 缓存标准化结果，silver 复用 |

另外：跳过文件时的告警从「逐条刷屏」改为前 3 个明列 + 汇总计数。

### 新增

- `bench/schemas.py`：6 个真实字段原型（金融 3 + 制造 3）
- `bench/run.py`：按批次生成数据集池，跑完整流水线，独立算出应得结果并逐项比对
- `bench/report.py` + `bench/report.md`：运行时间、吞吐、内存、内部计数对账

## v3.0.0 — 2026-10-22

### 项目级重构：把「一个引擎」拆成 bronze → silver → gold 分层流水线

不再把取数、清洗、聚合、写表、校验混在一个 `engine.py` 里。参照
[Databricks 的 medallion 架构](https://docs.databricks.com/aws/en/lakehouse/medallion)、
[Kedro 的 Data Catalog](https://docs.kedro.org/en/stable/catalog-data/data_catalog/)、
[dbt MetricFlow 的度量](https://docs.getdbt.com/reference/metric-properties)、
[Great Expectations / Soda 的校验分级](https://docs.soda.io/soda-documentation/soda-v3/sodacl-reference/user-defined)：

| 新增模块 | 职责 |
|---|---|
| `contracts.py` | 层间数据契约：`SourceFile` / `BronzeBatch` / `SilverTable` / `GoldCube` / `CheckResult` / `RunManifest` |
| `catalog.py` | 数据集注册表：`sources:` 声明多个异构数据源，按文件名解析，列名别名只写差异 |
| `layers.py` | `ingest`（bronze）/ `clean`（silver）/ `model`（gold）/ `check_*`（具名校验 + severity） |
| `pipeline.py` | 编排 6 个阶段，写血缘清单，`engine.process_files` 已退化为薄委托 |

- **bronze** 只入不改：保留原始行、加 `_source` / `_row_no`、记 sha256 与修改时间
- **silver** 逐步记账：丢空行 / 去重 / 日期过滤各丢了多少，能对上总数（`extract.rows_match_bronze`）
- **gold** 维度建模 + 度量；输出前先跑具名校验，`error` 阻断、`warn` 提示
- **血缘清单** `日报/<stamp>/run-<run_id>.json`：配置指纹、模板指纹、每个输入文件的 sha256、
  各阶段耗时、计数、校验结果、产出路径 —— 任何一版数字都能追溯到「用了什么」
- 新增 `tests/test_pipeline.py`：7 项契约断言 + 计数守恒 + 清单字段 + severity
- 新增 `docs/architecture.md`：分层说明、职责边界、与公开架构的对应、迁移现状

### 兼容性

- CLI、配置、产出文件格式不变；`engine.py` 的算子仍在原地（下一步按层搬进适配器）
- 你现有的 `config.yaml` 不需要改（`sources` 可缺省）

## v2.3.0 — 2026-10-22

### 度量（measure）：从「只会计数」到可配聚合

对照 dbt MetricFlow 与 Cube 的 measure 概念，新增 `quantify.measures`：

```yaml
quantify:
  measures:
    pass:  {agg: sum,  expr: 金额, format: int}
    fail:  {agg: count}
    optimize: {agg: count_distinct}
```

- 支持 `count / count_distinct / sum / avg / min / max`，以及 `format: int|float|percent|currency`
- 写进模板的就是度量值（如金额合计），明细仍是逐行
- 非 count 时自动关闭「各状态之和 == 总行数」这类计数校验，占比显示为 `—`，避免给出错误结论
- 非法 `agg` / `format` 在解析配置时直接报错，不静默降级
- 报表「运行口径」新增一行，说明三个状态各用的是什么度量
- 新增 `tests/test_measures.py`：6 种聚合 + 2 种格式 + 非法配置拒绝

### 文档：与公开项目对齐

- README 新增章节，逐条对照 MetricFlow 的 entities/dimensions/measures、
  Cube 的 measure 类型与 format、Great Expectations / Soda 的校验与 severity
- 明确列出仍未对齐的差距：派生指标、多度量并存、校验分级、增量读取

## v2.2.0 — 2026-10-22

### 列名识别：从「固定候选清单」换成「字段字典 + 归一化匹配」

原来的 `ingest.columns` 是一串中文候选名，只能适配同类业务表。真实场景是
「每天上万行、同时上百个数据集、列名各不相同」，因此：

- 新增 `excelreport/fields.py`：一份覆盖公开惯例的字段字典，来源见文件注释
  - Olist 公开订单集：`order_id` / `order_status` / `order_purchase_timestamp` / `payment_value` / `review_score`
  - Shopify 订单导出：`Id` / `Name` / `Financial Status` / `Created at` / `Total`
  - GA4 BigQuery 导出：`event_date` / `event_name` / `event_timestamp`
  - 数仓分区：`dt` / `ds` / `stat_date`；中文表头：`记录ID` / `状态` / `分类` / `原因` / `日期`
- 列名归一化：全角转半角、去 BOM、小写、去掉空格/下划线/连字符/括号
- 四轮匹配，前一轮命中后不再被后一轮覆盖：
  归一化精确 → 正则形态（`*id`/`*date`/`*status`/`dt`…）→ 互为子串（长度≥3）→ 相似度（≥0.82）
- `ingest.columns.*` 保留但语义改为「私有别名」，排在字典别名之前只用于补字典里没有的列
- 新增 `--inspect`/`--scan` 的列名解释：每个角色「从哪一列、怎么认出来的、置信度」
- 新增 `tests/test_fields.py`：用 Olist / Shopify / GA4 / 数仓 / 中文 / 脏列名 6 组真实表头回归

### 修复

- 短列名被长别名的子串抢走（`dt` 被 `record_type` 的 contains 命中），改为分轮全局匹配
## v2.1.0 — 2026-10-22

### 对外可发布：把内部业务词汇全部移出仓库

- 代码里的默认标签、默认分组、报告/告警文案改成中性词；行业词汇只留在使用者自己的
  config.yaml 里（通过 
eport.roles 定制报告称呼）。
- config.example.yaml 换成中性的完整示例（项目A/项目B、通过/不通过/待定、分类一/分类二），
  并重写 README 为「适配接口」说明。
- 测试改为自包含的中性示例域（	ests/fixtures/config.test.yaml + 现场合成模板），
  不再依赖任何真实业务数据或私有配置。

### 适配接口：两种启用模式

- **自助扫描** --scan 模板.xlsx --samples 目录：读模板认结构（sheet/表头行/项目列/五个锚点行/
  原因分组），读样本认列名、状态值、任务家族、日期；自动生成完整配置并打印推断报告。
- **人工自助** --wizard 模板.xlsx --samples 目录：自动推断打底，只问不确定的点
  （未识别的状态值归哪一档、未匹配的任务家族属于哪个项目）；--answers 可非交互复现。
- --init 保留为「不带样本的扫描」。
- 新增 YAML 输出器（dump_yaml_subset），扫描/向导直接生成可读配置。
- 新增 
eport.roles：报告与告警的称呼配置化。

### 修复

- 扫描时按模板实际结构选择「行标签列/子行标签列」（不再假定 A/B）。
- 原因分组在常见词匹配不到时，用结构推断（锚点行之间含子行的行）。
- --answers 的 JSON 兼容 UTF-8 BOM。
- 空结果值归为「未处理」，不再提示「无法归类」。
