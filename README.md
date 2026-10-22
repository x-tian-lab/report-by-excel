# report-by-excel

> 把「后台导出的原始数据 + 一张 Excel 汇总模板」对齐成可复核的量化汇总。
> **换模板、换行业都不用改代码**：跑一次适配向导生成配置即可。

每天有人从系统导出几份 csv/xlsx，再手工把数字填进一张带公式的 Excel 汇总表 ——
这个工具把这件事变成一条命令：

```
原始导出 ──▶ 认列名/归一状态 ──▶ 按模板分组汇总 ──▶ 写入模板输入区 ──▶ 日报 ──▶ QA ──▶ 归档
                                              （公式单元格一律不碰）
```

---

## 1. 三步上手

先装依赖（Python 3.10+）：

```bash
pip install -r requirements.txt        # pandas / openpyxl / python-dateutil（PyYAML 可选）
```

然后选一种方式让工具认识你的模板和数据（产物都是一份 `config.yaml`）：

### 方式 A：自助扫描（推荐）

```bash
python main.py --scan 模板.xlsx --samples 导出目录
```

读模板认结构，读一批样本数据认列名、状态值、项目名、日期，**自动生成完整配置**，
并打印一份推断报告：

```
模板侧
  sheet        : 汇总
  表头行       : 2
  项目列       : C..E（3 个）
  锚点行命中   : 5/5
  原因分组     : 分类一, 分类二
样本侧（1 个文件 / 10 行）
  结果值 → 归类：'通过'→通过  '不通过'→不通过  '待定'→待定
  日期解析覆盖 : 100%
  任务家族 → 模板项目：项目A_常规检查, 项目B_常规检查 …
```

### 方式 B：人工自助（逐项确认）

```bash
python main.py --wizard 模板.xlsx --samples 导出目录
```

自动推断打底，只把**不确定的点**逐个问你：没认出来的状态值归到哪一档、没匹配上的
任务家族属于哪个项目。也可以用 `--answers 答案.json` 把回答固化下来，便于复现和自动化。

### 之后

```bash
python main.py --check          # 校验配置与模板是否对得上
python main.py --inspect 某文件  # 体检：列名、项目归属、原因落位
python main.py --dry-run        # 只算不写
python main.py --once           # 正式跑（或双击 run.bat）
```

---

## 2. 适配接口：三段配置

所谓「适配」，就是把下面三段填对。`config.yaml` 就是这份接口的定义，
`--scan` / `--wizard` 都是帮你把这三段填好。

| 段 | 解决的问题 | 关键键 |
|---|---|---|
| **extract** 取数 | 源文件里哪一列是记录ID、结果、分类、原因、日期 | `ingest.columns.*`、`ingest.result_*` |
| **align** 对齐 | 源数据里的项目名/分类/原因，分别落到模板哪一列、哪一行 | `project.rules`、`excel.labels`、`excel.group_labels`、`clean.*` |
| **quantify** 量化 | 一条记录算几条、多标签怎么算、跨天怎么取 | `ingest.volume_exclude_blank`、`ingest.dedupe_scope`、`ingest.multi_value_policy`、`ingest.date_filter` |

`quantify` 三件事的默认取值（都能改）：

| 键 | 默认 | 含义 |
|---|---|---|
| `volume_exclude_blank` | `true` | 「总量」= 通过 + 不通过 + 待定，不含「未处理」 |
| `dedupe_scope` | `file` | 每个文件内按 ID 去重；同一记录被两个任务各处理一次算两条 |
| `multi_value_policy` | `split` | 一格多个标签时，每个标签各计一次 |
| `date_filter` | `latest` | 每个项目只统计它自己最新那一天，避免把昨天的导出一并算进来 |

---

## 3. 字段怎么被认出来（内置字段字典）

真实数据集的列名不会长一个样。所以列名不靠「候选清单逐项配」，而是靠一份
**字段字典 + 归一化匹配**（excelreport/fields.py）：

| 场景 | 典型列名 |
|---|---|
| [Olist 公开订单集](https://github.com/theammarngp-makes/olist-sales-analysis/blob/2dd601e1da5e3be4df2d99384ae337050d835e11/docs/data_dictionary.md) | order_id、order_status、order_purchase_timestamp、payment_value、
eview_score |
| [Shopify 订单导出](https://help.shopify.com/en/manual/fulfillment/managing-orders/exporting-orders) | Id、Name、Financial Status、Fulfillment Status、Created at、Total、Lineitem quantity |
| [GA4 BigQuery 导出](https://support.google.com/analytics/answer/7029846?hl=en) | event_date、event_name、event_timestamp |
| 数仓分区表 | dt、ds、stat_date、usiness_date |
| 中文业务表 | 记录ID、状态、结果、分类、一级原因、数据日期 |
| 脏/混合写法 | orderStatus、Amount(USD)、金额_cny、  Order ID   |

匹配分四轮（前一轮命中就不再看后一轮，避免 dt 被 
ecord_type 的子串抢走）：

1. **归一化精确**：全角转半角、去 BOM、小写、去掉空格/下划线/连字符/括号后比较
2. **正则形态**：*id / *date|*time|*_at / *status|*state|*result / *category|*type / *reason|*cause / dt、ds
3. **互为子串**：长度 ≥ 3 才参与
4. **相似度**：≥ 0.82（拼写差异）

私有字段在 ingest.columns.* 里写就行，会作为**自定义别名优先匹配**（字典里没有的列不用改代码）。
--inspect / --scan 会打印每个角色「从哪一列、怎么认出来的、置信度多少」。

---

## 5. 与公开项目对齐（借成熟概念，不自造词）

这套东西不是新发明，尽量沿用公开项目的既有词汇，避免用户学两套语言：

| 概念 | 公开项目里的叫法 | 本项目 | 取舍 |
|---|---|---|---|
| 唯一键 | dbt MetricFlow `entities`(type: primary/foreign) | `ingest.columns.call_id` | 只保留「主键」一种，模板是二维表不需要 join |
| 时间维度 | MetricFlow `defaults.agg_time_dimension` | `date.patterns` + `date_filter` | 多了「从文本里抽日期」和「每项目取最新一天」 |
| 分组维度 | MetricFlow `dimensions`(categorical) | `project.rules` + `excel.group_labels` | 维度值直接对应模板列/行 |
| 度量 | MetricFlow `measures.agg`、Cube measure `type` | `quantify.measures.{pass,fail,optimize}` | 只支持行级 6 种聚合，不支持派生指标 |
| 聚合方式 | `sum / max / min / count_distinct / avg`（Cube 另有 countDistinctApprox） | `count / count_distinct / sum / avg / min / max` | 不做近似去重、不做 runningTotal |
| 显示格式 | Cube `format: percent/currency/id` | `format: int / float / percent / currency` | 未实现 percent/currency 的单元格样式，只影响数值精度 |
| 数据校验 | Great Expectations expectation、Soda check + `severity` | `qa.*` 检查项 | **还没做 severity 分级**，目前只分「错误 / 提示」 |

参考：
[dbt 语义模型与 measures](https://docs.getdbt.com/reference/metric-properties)、
[Cube measure 类型与 format](https://raw.githubusercontent.com/cube-js/cube/be8533c15ca90c7548999d4e30a284db46e3f35f/docs/Schema/types-and-formats.md)、
[Great Expectations 的 expectation 定义](https://docs.greatexpectations.io/docs/core/define_expectations/create_an_expectation/)、
[Soda 的 checks 与 severity](https://docs.soda.io/soda-documentation/soda-v3/sodacl-reference/user-defined)。

### 已知差距（下一步）

| 差距 | 现状 | 影响 |
|---|---|---|
| 派生指标（比率/环比/占比） | 只做单层聚合 | 模板里的比率得靠 Excel 公式算（本项目正好不碰公式，所以能共存） |
| 多度量并存 | 一个状态桶一个度量 | 同一份数据出「金额 + 单量」两列，需要跑两次或改模板 |
| 校验分级 | 只有 错误/提示 | 无法按 severity 决定「阻断还是仅告警」 |
| 增量/流式 | 每批全量读入内存 | 单日上万行没问题；跨月历史需要分批跑 |

---

## 6. 模板怎么被识别（不写死行号）

脚本每次运行都按**标签**重新定位，所以你可以在模板里随意加减行：

| 配置 | 作用 |
|---|---|
| `excel.stat_sheet` / `excel.detail_sheet` | 汇总表、明细表分别在哪个 sheet |
| `excel.header_row` + `project_first_col` | 项目名在哪一行、从哪列开始 |
| `excel.project_last_col` | 项目列到哪结束；**留空 = 自动探测**（遇空表头或「总计」就停，加列不用改配置） |
| `excel.label_col` / `excel.child_label_col` | 行标签、明细子行标签在哪一列 |
| `excel.labels.date/volume/pass/fail/optimize` | 五个锚点行的标签（先精确匹配，再子串匹配） |
| `excel.group_labels` | 哪些行算「原因分组」，其下的子行按 `child_label_col` 取 |
| `excel.fallback_child_labels` | 某个原因在模板里没有对应行时，退到哪个子行 |
| `report.roles` | 报告和告警里的称呼（总量/通过/待定/未处理…），换行业只改这里 |

写入规则：

- 只写**输入区**；以 `=` 开头的单元格一律跳过，交给 Excel 自己算
- 写入后打「打开时全量重算」标记（`fullCalcOnLoad`），不依赖 xlwings/COM
- 明细没有数字就留空，不写 `0`
- 某项目当天没有数据，日期格写 `N/A`（`excel.no_date_text` 可改）
- 目标文件被 Excel 占用时，写成带时间戳的副本并提示，不会整批失败

---

## 7. 日报与 QA

每次跑完会生成一份 Markdown 日报，包含：

- **总览** + **运行口径**（当前用的是哪种去重/多标签/日期口径）
- **数据指纹**：几个文件 / 原始多少行 / 统计多少条 / 明细多少行 / 模板名与修改时间
  —— 便于事后追溯「这版数字是怎么来的」
- 分项目表、原因 Top、QA 提示

QA 检查（写 `log_dir/alert.log`，日报里也列）：

- 各状态之和 ≠ 总行数、出现无法识别的状态值（**错误**）
- 原因明细合计 ≠ 不通过/待定（多标签重复计数属预期，会说明是哪种）
- 某个原因在模板里没有落点 → 归到该分组的「其他」，并给样例
- 数据时间滞后超阈值、某项目完全没数据、待处理占比过高
- **识别不出项目的行**：不计入任何列，但一定点名并给样例

---

## 8. 命令

| 命令 | 作用 |
|---|---|
| `--scan 模板.xlsx --samples 目录` | 自助扫描，自动生成配置 |
| `--wizard [模板.xlsx] --samples 目录` | 人工自助，逐项确认（`--answers` 可非交互） |
| `--init 模板.xlsx` | 只读模板生成配置（= 不带样本的扫描） |
| `--remap [目录]` | 模板改名/加列后体检：哪些列的数据落不进去，并给建议 |
| `--check` | 只校验配置 + 模板结构 |
| `--inspect 文件` | 只体检单个源文件，不写任何东西 |
| `--once` / `--watch --interval 300` | 扫一次 / 常驻轮询 |
| `--replay [YYYYMMDD]` | 重跑已归档的数据（模板改过要重出这一版时用） |
| `--file a.csv b.csv` | 只处理指定文件 |
| `--dry-run` / `--no-move` | 只算不写 / 不移动源文件 |

`run.bat` 每次开跑前会自动执行一次 `--check`（不到 1 秒），配置或模板对不上就**直接中止**，
并提示去跑 `run.bat remap`；启动时还会检查输出目录里有没有 Excel 的 `~$` 锁文件。

---

## 9. 目录

```
.
├─ main.py                    # 兼容入口
├─ excelreport/
│  ├─ contracts.py            # 层间数据契约（Bronze/Silver/Gold/Manifest）
│  ├─ catalog.py              # 数据集注册表（sources 配置）
│  ├─ fields.py               # 字段字典（列名归一化 + 四轮匹配）
│  ├─ layers.py               # bronze / silver / gold 三层 + 具名校验
│  ├─ pipeline.py             # 编排 6 阶段 + 血缘清单
│  ├─ engine.py               # 底层算子与输出适配（待按层迁移）
│  └─ wizard.py               # --scan / --wizard / --remap / --init
├─ config.example.yaml        # 完整配置示例（含 sources 注册表）
├─ docs/architecture.md       # 分层设计与公开架构对照
├─ tests/                     # 契约、字段、度量、家族快照、全流程
├─ run.bat / run.ps1          # Windows 双击运行
└─ requirements.txt
```

---

## 10. 测试

```bash
python tests/selftest.py          # 造样例数据跑全流程，逐格断言（70 项）
python tests/test_families.py     # 任务家族映射快照 + 原因落位顺序无关 + 日期区间
python tests/verify_real_run.py 输出.xlsx   # 核对一次真实产出
```

`tests/selftest.py` 不需要真实文件：模板是现场合成的，配置用 `tests/fixtures/config.test.yaml`，
所以 CI 里也能跑（`.github/workflows/ci.yml`）。覆盖：4 种状态、多标签重复计数、
日期区间文本、无数据写 N/A、空格留空、未映射告警、公式保留与独立重算、明细写入、
日报生成、文件流转、重复运行无副作用。

---

## 11. 已知限制

- 只支持「一行一个指标、一列一个对象」的二维模板；自由版式需要自己改 `excel.*`
- 日期靠「说明列里的文本」或日期列解析，取不到时会兜底并在日报里点名
- 多标签按 `split` 计数时，分组小计会大于「不通过/待定」总数（这是口径，不是 bug）
- 公式不重算，只打重算标记；没装 Excel / LibreOffice 也能跑
- `PyYAML` 缺失时使用内置的 YAML 子集解析器（不支持多行字符串与锚点）

## License

MIT
