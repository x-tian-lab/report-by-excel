# report-by-excel

**把「每天手工导出数据、再手填一张 Excel 汇总表」变成一条可复核的命令。**

Excel 模板填充 · 日报 QA · 量化中间层 · 归因 · 行情侧 · 换源闸门

`Python 3.10+` · `量化层零第三方依赖` · `MIT`

![量化看板：一句话结论 + 证据](docs/images/shot-quant.png)

---

## 0. 它到底替你做了什么

| 现在的做法 | 用了之后 |
|---|---|
| 从后台导出 csv/xlsx，人工把数字填进带公式的汇总表 | 一条命令写进模板的**输入区**，公式格一个都不碰 |
| 换模板、换行业就得改代码 | `--scan` 读一遍模板和样本，自动生成配置；换模板只改 yaml |
| 数字对不上，没人说得清哪一版是对的 | 每次运行留**数据指纹 + 血缘清单**，还能和日报逐项对账 |
| 「今天比昨天差」——是真差还是噪声？ | 95% Wilson 区间 + 稳健 z，只给四种判断，噪声不算结论 |
| 「差了」但不知道差在谁身上 | shift-share 归因，把总差异拆到项目、再拆到一级原因 |
| 换个数据源，数字悄悄变了 | 换源前先跑 **parity 闸门**：涨跌幅、近 20 日逐根、成交额三项对齐才放行 |
| 报告在群里发完就没了 | 单文件看板 + Markdown + JSON，同一份结论三种出口 |

一句话：**它不替你决定业务，它负责让「数字是怎么来的」永远说得清。**

---

## 1. 三十秒看懂

```
                         ┌──────────────────────────────────────────┐
 后台导出 csv/xlsx  ──▶  │  excelreport/   取数 → 对齐 → 量化 → 写表  │──▶ 汇总表（公式保留）
                         │                 ↓ 日报 md / QA / 血缘清单  │
                         └──────────────────────────────────────────┘
                                        │ 同一批数字，重算一遍
                                        ▼
                         ┌──────────────────────────────────────────┐
                         │  quant/        事实表 → 指标 → 判断 → 归因 │──▶ 看板 / 简报 / JSON
                         │                 ↑ 对账 + 质量闸门          │
                         └──────────────────────────────────────────┘
                                        ▲
                         ┌──────────────┴───────────────────────────┐
                         │  quant/sources/  行情（第二个数据源）      │
                         │  东财 / CSV / 你自己的 adapter            │
                         └──────────────────────────────────────────┘
```

三个关键取舍：

1. **公式不碰。** 只写输入区，`=` 开头的单元格一律跳过，写完打 `fullCalcOnLoad` 标记让 Excel 自己算。
2. **比率不落库。** 只存计数，比率查询时现算 —— 分母一变（补数、改口径）比率就作废。
3. **判断必须可证伪。** 每个结论都带区间或 z 值；样本不够就说「样本不足」，不硬下结论。

---

## 2. 跑起来长什么样

### 2.1 一天的质检：一句话结论 + 证据

看板（上图）最上面只有一句话，下面全是证据：

```
今天 101 通质检里有 27 条不通过，错误率 26.73%
比近 7 天平均（12.42%）高 14.31 个百分点，明显变差

质检量 101（通过 71 / 不通过 27 / 待优化 3）
错误率 26.73%  95% 区间 19.1%~36.1%
近 7 天平均 12.42%  →  +14.31pp，明显变差
```

再往下是趋势带 95% 区间、分项目判断、错峰对比（上周同日）、稳健 z。
**「正常」不等于没问题，只等于这次差异说明不了什么。**

> 文中与截图的数据都来自 `python tools/make_demo.py` 生成的**脱敏示例**，不是任何真实业务数据。

### 2.2 差在哪：归因，以及「拒绝归因」

![归因：项目层 + 原因层双重分解](docs/images/shot-attrib.png)

这张图是项目的核心差异点，值得逐行看：

- **项目层**：合计 +14.31pp 里，项目A 贡献 +15.24pp（占 106%），项目C 是 **−1.69pp** —— 它在变好，只是被平均数掩盖了。
- **原因层**：项目A 的 +30.6pp 拆成「原因甲 +13.9pp（整体+结构）」「原因乙 +9.2pp（跟随整体）」。
  「跟随整体」的意思是：它自己的占比没变，只是被大盘拖累，**别在这个原因上找根因**。
- **项目B / 项目C：不下分解。** 整体差异不显著（区间重叠），此时把 Δ 拆到原因上属于过度解读，工具直接拒绝。

### 2.3 行情：第二个数据源，同一条管道

![行情看板](docs/images/shot-market.png)

换源只改适配器，分析、判断、渲染一行不动。红涨绿跌按 A 股习惯；
盘中那根 K 线单独标出来，不参与任何收盘统计。

### 2.4 换源之前：先比对，再换

![多源一致性比对](docs/images/shot-parity.png)

`tools/parity.py` 拿两份统一 CSV 逐根对齐。判词不是「像不像」，而是分三种：

| 判词 | 含义 | 能不能换 |
|---|---|---|
| 完全一致 | 收盘价、涨跌幅都在容差内 | 直接换 |
| 复权口径差异 | 涨跌幅全一致，只是前复权基准不同 | 能换，**但别把两个源的历史拼起来** |
| 原始数据不同 | 涨跌幅都对不上 | 不能换，先查清哪个是错的 |

---

## 3. 核心能力

### 3.1 适配：换模板 / 换行业不改代码

| 能力 | 说明 |
|---|---|
| `--scan` 自助扫描 | 读模板认结构，读样本认列名/状态值/项目/日期，直接产出 `config.yaml` |
| `--wizard` 人工自助 | 自动推断打底，只把不确定的点逐个问你；`--answers` 可固化回答，便于复现 |
| 字段字典 + 四轮匹配 | 归一化精确 → 正则形态 → 互为子串 → 相似度，脏列名（`OrderStatus`、`金额（CNY）`）也能认 |
| 标签定位，不写死行号 | 每次按「日期/总量/通过/不通过」等标签重新找行，模板加行删行都不用改配置 |
| `--remap` 体检 | 模板改名/加列后，告诉你哪些列的数据落不进去 |
| 三种量化口径可配 | 一条记录算几条、多标签怎么算、跨天取哪一天 |

### 3.2 计算：Excel 那一侧

| 能力 | 说明 |
|---|---|
| 公式零侵入 | 只写输入区，`=` 开头跳过；写完打全量重算标记，不依赖 COM/xlwings |
| 明细 sheet | 不通过/待定的逐条明细，表头不改动 |
| 血缘清单 | 每次运行一个 `run-*.json`：输入文件 sha256、模板指纹、四个阶段、计数守恒校验 |
| 日报 + QA | Markdown 日报；QA 写 `alert.log`：状态之和≠总量、原因无落点、项目识别不出并给样例 |
| 纯文本日报 | `--case-summary` 按「项目 → 一级原因 → 二级原因」出一个项目一个 txt，可转 docx |
| 文件流转安全 | 目标被 Excel 占用时写带时间戳的副本并提示，不会整批失败 |

### 3.3 判断：量化中间层

| 能力 | 说明 |
|---|---|
| 显式日历 | 「工作日没数据」是异常，「周末没数据」是正常，两者不混 |
| 声明式指标 | `metrics.yaml` 加几行就多一个指标（`Ref / Mean / Slope / Rank / Std` 等算子） |
| 统计口径 | 比率必带 95% Wilson 区间；异常判定用中位数 + MAD 的稳健 z，单日暴涨带不跑阈值 |
| 变点检测 | CUSUM，找「从哪天开始变坏」，而不是只看今天 |
| 归因 | shift-share 双重分解：整体效应（被环境拖累）+ 结构效应（自己占比上升）；不显著时拒绝分解 |
| 质量闸门 | `error` 阻断结论、`warn` 只提示；对账不一致时报告顶部直接写「结论不可用」 |
| 前视自检 | `verify` 注入前视 bug，验证自检本身有效 —— 自检本身也可能是坏的 |
| 三种出口 | 单文件看板（零外链）/ Markdown 简报 / 机器可读 JSON |

### 3.4 行情：第二个数据源

| 能力 | 说明 |
|---|---|
| 适配器边界 | 源只负责返回统一 `Bar`；分析层不知道数据来自 CSV、东财还是你的私有接口 |
| 口径归一 | `600519` / `sh600519` / `600519.sh` → `600519.SH`；价格单位元，成交量统一为**股**，涨跌幅为百分数 |
| 盘中防护 | 收盘前抓到的末根 K 线标 `is_final=0`，不参与收盘统计，落 CSV 时一起写进去 |
| 幂等入库 | `(date, symbol)` upsert，重抓覆盖旧值（复权价会被源站修正），重复跑不会变两行 |
| 6 项数据检查 | OHLC 自洽、涨跌幅一致（error）；零成交、日历缺口、数据滞后、盘中（warn） |
| 多源比对 | `parity.py` 换源闸门；`selftest_sources.py` 跨板块可用性/速度自测 |

---

## 4. 快速开始

```bash
pip install -r requirements.txt      # pandas / openpyxl / python-dateutil（PyYAML 可选）
```

**第一步：让工具认识你的模板和数据**（产物是一份 `config.yaml`）

```bash
python main.py --scan 模板.xlsx --samples 导出目录
```

**第二步：先看一遍，不写任何东西**

```bash
python main.py --check          # 配置与模板对不对得上
python main.py --inspect 某文件  # 体检：列名、项目归属、原因落位
python main.py --dry-run        # 只算不写
```

**第三步：正式跑**

```bash
python main.py --once           # 或者双击 run.bat
```

**想看带判断的分析，接上量化层**（不接也能用，Excel 那一侧独立可用）

```bat
run_quant.bat                   :: 增量摄取 → 出简报 → 弹看板
run_quant.bat 20261124          :: 只重跑某天
run_quant.bat attr              :: 只拆「差在哪个原因上」
run_quant.bat verify            :: 改了分析代码后，检查有没有偷看未来
```

**想看行情**（不需要任何 API key，默认走公开接口）

```bat
run_market.bat                  :: 取数 → 归一 → 入库 → 出看板
run_market.bat report           :: 不联网，用库里数据重出看板
run_market.bat quality           :: 只看数据检查
run_market.bat load bars.csv     :: 从本地 CSV 导入（离线重放 / 换源兜底）
```

**不想接自己的数据，先看看长什么样**

```bash
python tools/make_demo.py       # 生成脱敏示例 → docs/demo/dashboard.html
```

---

## 5. 两条数据管道，一套骨架

| | 质检侧（默认） | 行情侧 |
|---|---|---|
| 粒度 | 日 × 项目 | 日 × 标的 |
| 事实表 | `fact_day_project` / `fact_reason` / `fact_family` | `fact_bar` |
| 审计表 | `recon`（与日报对账） | `fact_market_check`（6 项检查） |
| 指标 | `metrics.yaml` | `market_metrics.yaml`（同一个引擎） |
| 判断 | Wilson + 稳健 z + CUSUM | 稳健 z（中位数/MAD） |
| 出口 | 看板 / 简报 / JSON | 看板 / 简报 / JSON |

共用一个 SQLite（`quant/data/quant.db`），所以后面要做「质检质量 vs 业务节奏」这类跨源分析时不用搬数据。

---

## 6. 适配哪些 AI 工具

这里说的是**接口怎么被 AI 用**，不是「已发布官方插件」。四条路径都验证过可行：

| 类别 | 典型工具 | 怎么接 | 仓库里对应的东西 |
|---|---|---|---|
| **对话式 AI** | ChatGPT / Claude / Gemini / 豆包 / Kimi | 把 `README` + `docs/quant-layer.md` 当上下文，让它按你的口径解释结论；把 `metrics_*.json` / `market_*.json` 贴进去让它做二次分析 | `docs/`、`quant/out/*.json` |
| **代码代理** | Cursor / Claude Code / Codex CLI / Copilot / 通义灵码 / Trae | 让它读仓库改代码。接新数据源 = 实现一个返回 `list[Bar]` 的 `fetch()`；加指标 = 改 yaml 一行；所有改动都有测试兜底 | `quant/sources/`、`*_metrics.yaml`、`tests/` |
| **Agent / 工作流** | Dify、n8n、Coze、Claude Desktop（MCP）、自建 Agent | CLI 是稳定接口：`python -m quant market load x.csv` 进、JSON 出。适合「AI 取数 → 落统一 CSV → 入库 → 出结论」这条链路 | `python -m quant ...`、`tools/fetch_opensource.py` |
| **BI / 表格** | Excel / Power BI / 飞书多维表 | 直接吃 xlsx 输出或 JSON；不落比率，BI 侧想怎么算就怎么算 | `quant/out/*.json`、模板 xlsx |

**给 AI 读的最小上下文（三个文件就够）**

```
README.md                 用来回答「这东西能干什么」
docs/quant-layer.md       口径与判断规则（为什么说「不显著」而不是「变好了」）
quant/out/metrics_<date>.json   当天全部数字，机器可读
```

**为什么它对 AI 友好**：所有结论都带 `verdict` 字段和区间，AI 不需要「猜语气」；
所有数字都能溯源到事实表；`--inspect` / `--scan` 会把「这一列是怎么认出来的」打出来，
AI 改配置时不用盲猜。

---

## 7. 目录

```
.
├─ excelreport/            # 取数 → 对齐 → 量化 → 写表（Excel 侧）
│  ├─ contracts.py         #   层间契约：Bronze / Silver / Gold / Manifest
│  ├─ fields.py            #   字段字典 + 四轮匹配
│  ├─ layers.py            #   三层实现 + 具名校验
│  ├─ pipeline.py          #   六阶段编排 + 血缘清单
│  └─ wizard.py            #   --scan / --wizard / --remap
├─ quant/                  # 量化中间层（只用标准库）
│  ├─ schema.py store.py   #   SQLite：维度 / 事实 / 审计
│  ├─ ingest.py            #   原始数据 → 事实表 + 与日报对账
│  ├─ analyze.py attrib.py #   裁决、归因、趋势
│  ├─ expr.py metrics.py   #   声明式指标引擎
│  ├─ quality.py guard.py  #   质量闸门、前视自检
│  ├─ render.py            #   看板 / 简报 / 终端摘要
│  ├─ market.py            #   行情简报与检查
│  └─ sources/             #   适配器：eastmoney / csvfile / 你自己的
├─ tools/                  # 独立工具，不进主包
│  ├─ fetch_opensource.py  #   第三方源取数 → 统一 CSV
│  ├─ parity.py            #   换源前的一致性闸门
│  ├─ selftest_sources.py  #   跨板块、跨源可用性/速度自测
│  └─ make_demo.py         #   脱敏示例数据 → 可截图
├─ docs/
│  ├─ architecture.md      # 分层设计与公开项目对照
│  ├─ quant-layer.md       # 量化层设计（口径、判断、为什么不那么做）
│  ├─ opensource-sources.md# 开源数据源调研与实测
│  └─ images/              # README 截图
├─ tests/                  # 7 套自测，全部离线可跑
└─ run.bat / run_quant.bat / run_market.bat
```

---

## 8. 测试

```bash
python tests/selftest.py           # Excel 全流程，逐格断言（70 项，自带合成模板）
python tests/test_quant_layer.py   # 量化层（68 项）
python tests/test_market_layer.py  # 行情层（46 项）
python tests/test_pipeline.py      # 分层契约 + 血缘
python tests/test_fields.py        # 字段字典 6 组真实表头
python tests/test_measures.py      # 度量聚合口径
python tests/test_families.py      # 任务家族映射 + 原因落位
```

`selftest.py` 不需要真实文件：模板现场合成、配置用 `tests/fixtures/config.test.yaml`，
所以 CI 里也能跑。断言的重点都是**改坏了不会报错、只会悄悄给错结论**的地方：
公式保留与独立重算、多标签重复计数、无数据写 `N/A`、盘中 K 线不能当收盘价、
对账不一致必须阻断、注入前视 bug 必须被抓到。

---

## 9. 已知限制

| 限制 | 现状 |
|---|---|
| 只支持二维模板 | 「一行一个指标、一列一个对象」；自由版式要自己改 `excel.*` |
| 派生指标 | Excel 侧只做单层聚合，比率交给模板公式（本项目不碰公式，所以能共存） |
| 校验分级 | 只有 `error` / `warn` 两级，还没到 Great Expectations 那种自定义 severity 体系 |
| 增量/流式 | 每批全量读入内存；单日上万行没问题，跨月历史要分批 |
| 行情只有日线 | 分钟线、财务数据没接；`fact_bar` 粒度是「日 × 标的」 |
| 复权因子不校验 | 只信源站的前复权结果；做严格回测得自己维护因子 |
| 接口会限流 | 连续失败会熔断；库里的历史数据仍可用，`report` 断网也能出看板 |
| 某家独有的标的接不住 | 多源能解决「一家挂了换另一家」，解决不了「只有这一家有」 |

---

## 10. 参考与概念来源

不新造词，尽量沿用公开项目的既有说法：qlib 的显式日历与表达式引擎、
Great Expectations / Soda 的具名校验与 severity、dbt MetricFlow 的 entities/measures、
shift-share 的结构分解、freqtrade 的 lookahead 自检。

详见 [`docs/architecture.md`](docs/architecture.md) 与 [`docs/quant-layer.md`](docs/quant-layer.md)。

## License

MIT
