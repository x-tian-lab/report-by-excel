# 架构：分层的取数 → 清洗 → 建模 → 输出

这份文档解释「为什么代码是这样分的」，以及每一层对应到哪些公开项目的成熟做法。

## 1. 参考的公开架构

| 参考 | 借了什么 |
|---|---|
| [Databricks Medallion 架构](https://docs.databricks.com/aws/en/lakehouse/medallion) | **bronze / silver / gold 三层**：bronze 只入不改、silver 校验去重、gold 做维度建模与聚合 |
| [Kedro Data Catalog](https://docs.kedro.org/en/stable/catalog-data/data_catalog/) | **数据集注册表 + validator**：数据源声明在配置里，节点是纯函数 |
| [dbt MetricFlow](https://docs.getdbt.com/reference/metric-properties) | **entities / dimensions / measures**：度量的聚合方式（sum/count_distinct/…） |
| [Cube](https://raw.githubusercontent.com/cube-js/cube/be8533c15ca90c7548999d4e30a284db46e3f35f/docs/Schema/types-and-formats.md) | measure 类型与 `format` |
| [Great Expectations](https://docs.greatexpectations.io/docs/core/define_expectations/create_an_expectation/) / [Soda](https://docs.soda.io/soda-documentation/soda-v3/sodacl-reference/user-defined) | **具名校验 + severity 分级** |

## 2. 分层与模块

```
excelreport/
  contracts.py   层间数据契约：SourceFile / BronzeBatch / SilverTable / GoldCube / CheckResult / RunManifest
  catalog.py     数据集注册表：sources 配置 → DatasetSpec → 按文件名解析（Kedro catalog 风格）
  fields.py      字段字典：列名归一化 + 四轮匹配（Olist / Shopify / GA4 / 数仓 / 中文）
  layers.py      ingest(bronze) / clean(silver) / model(gold) / check_*(校验)
  pipeline.py    编排 6 个阶段 + 写血缘清单
  engine.py      底层算子与输出适配（读文件、聚合原语、Excel/Markdown 渲染、归档）
  wizard.py      适配向导：--scan / --wizard / --remap / --init
```

数据流：

```
文件 ──ingest──▶ BronzeBatch ──clean──▶ SilverTable ──model──▶ GoldCube ──render──▶ xlsx + md
                     │                      │                    │
                  出处列            丢空行/去重/日期过滤      度量聚合 + 明细
                     └────────────── RunManifest（血缘 + 指纹）──────────────┘
```

## 3. 每层的职责边界

### bronze（`layers.ingest`）

- 只做「读进来 + 记出处」：加 `_source`、`_row_no`，记 sha256 与文件修改时间
- **不做任何清洗**，出问题能回到原始行
- 对应 medallion 的 bronze：保留原始状态，便于审计与重跑

### silver（`layers.clean`）

顺序固定，每一步都记账（丢了多少、为什么）：

1. `standardize`：按字段字典把列名认成语义角色
2. 丢全空填充行（导出尾部常见）
3. 按 `dedupe_scope` 折叠重复（file / global）
4. `apply_date_filter`：每项目只保留最新一天（`latest` / `stamp` / `off`）

产出 `SilverTable`，带 `dropped_blank / dropped_duplicate / date_filtered`。

### gold（`layers.model`）

- 维度：项目（模板列）× 分类（分组行）× 原因（子行）
- 度量：`quantify.measures.*`（count / count_distinct / sum / avg / min / max）
- 产出 `GoldCube`（`aggs` + `detail`），可直接渲染

### checks（`layers.check_contracts` / `check_gold`）

具名校验，每条带 `severity`：

| 名称 | severity | 含义 |
|---|---|---|
| `extract.rows_match_bronze` | error | bronze 行数 = silver + 丢空行 + 去重 + 日期过滤（计数守恒） |
| `silver.has_result_column` | error | 认出结果列 |
| `silver.not_empty` | error | 清洗后还有数据 |
| `gold.status_sum_equals_rows` | error | 各状态之和 = 总行数（仅在全部 measure 为 count 时） |
| `gold.project_mapping_complete` | error | 没有「识别不出项目」的行 |
| `gold.target_columns_exist` | error | 映射到的项目在模板里存在 |
| `gold.result_values_known` | error | 没有未知状态值 |
| `gold.blank_ratio_within_threshold` | warn | 空白占比在阈值内 |

`error` 会阻断结论（`run_qa` 的其余文案原样作为 `gold.qa_error` / `gold.qa_warning` 保留）。

### 血缘清单（`RunManifest`）

每次运行写 `日报/<stamp>/run-<run_id>.json`：

```json
{
  "run_id": "20261021-103045",
  "version": "3.0.0",
  "config": {"path": "...", "sha256": "..."},
  "template": {"name": "汇总模板.xlsx", "sha256": "...", "mtime": "..."},
  "stages": [{"stage": "bronze.ingest", "seconds": 0.42, "files": 3, "rows": 2004}, ...],
  "counts": {"bronze_rows": 53409, "silver_rows": 2004, "detail_rows": 481},
  "checks": [{"name": "gold.project_mapping_complete", "severity": "error", "passed": true}],
  "inputs": [{"name": "导出_1.csv", "sha256": "...", "rows": 12000, "records": 480}],
  "outputs": {"excel": "...xlsx", "report": "...md"}
}
```

有了它，任何一版数字都能回答：**用了哪几个文件（含指纹）、当时的配置和模板是什么、经过哪些阶段、各阶段花了多久、校验结果如何**。

## 4. 多数据集（上百个异构数据源）

`config.yaml` 里声明，不动代码：

```yaml
sources:
  - name: orders
    patterns: ["订单导出_*.csv"]
    columns: {call_id: [order_id], result: [order_status]}   # 只写差异
  - name: events
    patterns: ["events_*.csv"]
# 都没命中的文件走 default（= 全局 ingest 配置）
```

`catalog.cfg_for()` 会把该数据集的列名别名**合并到全局配置之上**，`_source` 列同时记录它属于哪个数据集。

## 5. 迁移现状（诚实说明）

| 模块 | 状态 |
|---|---|
| contracts / catalog / layers / pipeline | **新增**，流水线与校验已经在这里跑 |
| engine.process_files | 已退化为薄委托（`run_batch`） |
| engine 里的算子（standardize / aggregate / write_workbook / write_report / run_qa） | 仍是实现体，下一步按层搬进 `render/`、`transform/` |

也就是说：**编排、契约、校验、血缘已经是分层结构**，底层算子还在 `engine.py` 里待迁。
这么做是为了不打断每天在跑的批处理 —— 每迁一个算子，跑一次 `tests/selftest.py`。
