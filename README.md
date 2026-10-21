# excel-template-report

> 按 Excel 模板自动汇总原始数据、填表、出日报的命令行工具。
> **换一个模板不用改代码**：跑一次 `--init` 生成配置，改几个路径就能跑。

适合这类日常：有人每天从平台导出几份 csv/xlsx，然后手工把这些数字填进一张
带公式的 Excel 日报模板。这个工具把「导出 → 清洗 → 汇总 → 填表 → 出日报 → 归档」
串成一条命令，数据对不上时会给告警而不是静默出错。

```
原始导出 ──▶ 清洗/映射 ──▶ 汇总 ──▶ 写入模板输入区 ──▶ Markdown 日报 ──▶ QA ──▶ 归档
                                    （公式区绝不覆盖）
```

## 它解决什么问题

- 每天重复的复制粘贴、手算合计、按原因分桶
- 项目名在源文件里写成 `【纵腾US妥投_西语_常规质检】`，模板里却叫 `纵腾外呼妥投_西语_老版本`
- 一格塞多个标签（`基建问题,业务问题`），统计口径说不清
- 平台导出的日期藏在任务名里（`通话日期261014-15`、`通话日期(美)261015`）
- 同一通话被多个任务各检查一次，算一次还是算两次
- 模板里的公式列被脚本覆盖，或者填充的 0 把版面弄脏

## 安装

```bash
pip install -r requirements.txt      # pandas / openpyxl / python-dateutil（PyYAML 可选）
python main.py --version
```

Windows 上也可以直接双击 `run.bat`。需要 Python 3.10+。

## 快速开始（适配你自己的模板）

```bash
# 1) 让工具读一遍你的 Excel 模板，生成配置草稿
python main.py --init "D:/我的项目/日报模板.xlsx" --config my.yaml

# 2) 它会打印模板结构 + 自检结果，认不出的地方给了提示
#    → 改 my.yaml 里的 paths.*（五个目录）和 excel.labels（行标签）

# 3) 校验配置能不能对上模板
python main.py --check --config my.yaml

# 4) 拿一个真实导出文件体检：列名认不认得、项目名映射对不对、原因落到哪一行
python main.py --inspect "D:/我的项目/导出/某个文件.csv" --config my.yaml

# 5) 按提示补 project.rules（项目名正则 → 模板表头名），再空跑一遍
python main.py --file "D:/我的项目/导出/某个文件.csv" --config my.yaml --dry-run

# 6) 正式跑
python main.py --once --config my.yaml
```

`--init` 能自动认出：sheet、项目表头行与列范围、日期行、量行、通过/不通过/待优化行，
以及每个 **原因分组** 下的子行。认不出的会退到默认值并标注 `TODO`。

## 每天怎么用

1. 把平台导出丢进 `paths.download_dir`
2. `python main.py --once`（或双击 `run.bat`）
3. 打开 `paths.output_dir` 里当天的 xlsx；Markdown 日报在 `paths.report_dir`
4. 源文件自动归档到 `processed_dir/<YYYYMMDD>/`，失败的在 `failed_dir`

## 命令

| 命令 | 作用 |
|---|---|
| `--once` | 扫描下载目录处理一次 |
| `--watch --interval 300` | 常驻轮询 |
| `--file a.csv b.csv` | 只处理指定文件 |
| `--init 模板.xlsx` | 读模板生成配置草稿 |
| `--remap [目录]` | 扫描任务家族 vs 模板表头，找出改名后对不上的列（模板改过名就跑一次） |
| `--replay [YYYYMMDD]` | 重跑已归档的数据（模板改过要重出这一版时用），不会移动源文件 |
| `--check` | 只校验配置 + 模板结构 |
| `--inspect 文件` | 只体检，不写任何东西 |
| `--dry-run` | 只计算，不写 Excel/报告、不移动文件 |
| `--no-move` | 不移动源文件 |
| `--date 20261016` | 指定报告日期戳 |

`run.bat` 每次开跑前会自动执行一次 `--check`（不到 1 秒）；配置或模板对不上就**直接中止**，
并提示去跑 `run.bat remap`。启动时还会检查输出目录里有没有 Excel 的 `~$` 锁文件，提前提醒你先关掉。

## 模板怎么被识别（不用改代码的地方）

脚本**不写死行号**，每次运行按标签重新定位，所以你可以在模板里加行减行：

| 配置 | 作用 |
|---|---|
| `excel.stat_sheet` | 统计表在哪个 sheet |
| `excel.header_row` + `project_first_col` | 项目名在哪一行、从哪列开始 |
| `excel.project_last_col` | 项目列到哪结束；**留空 = 自动探测**（遇空表头或「总计」就停，模板加列不用改配置） |
| `excel.labels.date/volume/pass/fail/optimize` | 五个锚点行的标签（先精确匹配，再子串匹配） |
| `excel.group_labels` | 哪些标签的行算「原因分组」（如 基建问题/业务问题/体验问题） |
| `excel.child_label_col` | 原因子行的标签在哪一列 |
| `excel.fallback_child_labels` | 原因在模板里没有对应行时退到哪（默认「其他问题」） |

**模板改名/加列后**先跑一次体检，它会告诉你哪些列对不上：

```bash
python main.py --remap "已处理/20261021"     # 或双击 run.bat remap
```

输出会列：模板表头、每个任务家族落到的列、以及「模板里没有的列」＋最接近的候选名。

写入规则：
- 只写**输入区**；凡是以 `=` 开头的格子一律跳过，交给 Excel 自己算
- 写入后打上「打开即全量重算」标记（`fullCalcOnLoad`），不依赖 xlwings/COM
- 细分原因**没有数字就留空，不写 0**
- 当天没有任务的项目，日期格写 `N/A`（`excel.no_date_text` 可改）
- 目标文件被 Excel 占着时，自动改写成 `名字_HHMMSS.xlsx` 并告警，不会整批失败

## 数据侧的口径（可配）

| 配置 | 说明 |
|---|---|
| `ingest.columns.*` | 源文件列名候选，按顺序精确匹配，再退子串匹配 |
| `ingest.result_pass/fail/optimize/blank` | 把各种写法归一成四种状态（含 `待质检`） |
| `ingest.volume_exclude_blank` | 「总量」是否扣掉待质检 |
| `ingest.dedupe_scope` | `file` = 每个文件内去重（同通话被多个任务检查算多条）；`global` = 全局只算一次 |
| `ingest.multi_value_policy` | `split` = 每个标签各计一次；`first` = 每条只计一次；`primary` = 只取第一个 |
| `ingest.date_filter` | **`latest`（默认）= 每个项目只统计它自己最新那一天**，防止把昨天导出的一起算；`stamp` = 只取报告日；`off` = 不筛选 |
| `project.rules` | 有序正则 → 模板项目名，先匹配 `任务说明`，再匹配 `任务类型` |
| `date.patterns` | 从任务名里抽日期，支持 `261014`、`(美)261015`、`_261019`、`261014-15`、`10.8`、`10/8` |
| `date.fallback` | 抽不到时依次退：项目内最大 → 全局最大 → 文件修改时间 |
| `qa.blank_ratio_warn_by_project` | 给个别项目单独放宽「待质检占比」阈值，如 `{新石器外呼: 0.95}` |

## QA 告警

不通过就写 `log_dir/alert.log`，日报里也列出来：

- 各状态之和 ≠ 总行数、出现无法识别的结果值（**错误**）
- 原因明细合计 ≠ 不通过/待优化（多标签重复计数属预期，会说明是哪种）
- 原因在模板里没有落点 → 归到「其他问题」并给样例
- 数据时间滞后超阈值、某项目完全没数据、待质检占比过高
- **识别不出项目的行**：不会计入任何列，一定会点名并给 `任务说明` 样例

## 目录

```
.
├─ main.py                  # 兼容入口（python main.py ...）
├─ excelreport/
│  ├─ engine.py             # 引擎：读入 → 清洗 → 汇总 → 写表 → 出日报 → QA → 归档
│  └─ wizard.py             # --init 适配向导
├─ config.example.yaml      # 配置模板（复制成 config.yaml）
├─ docs/example-qc-daily.md # 一个真实案例：质检日报（含踩过的坑）
├─ tests/                   # 自检、真实数据核对、公式求值器
├─ run.bat                  # Windows 双击运行
└─ requirements.txt
```

## 测试

```bash
python tests/selftest.py                     # 造样例数据跑全流程，逐格断言
python tests/verify_real_run.py 输出.xlsx     # 核对一次真实产出（口径/公式/明细）
```

`selftest.py` 不需要真实数据，覆盖：模板结构识别、四态计数、多标签重复计数、
原因落位与兜底、日期区间文本、空格留空、未映射告警、公式保留与独立重算、
明细写入、日报生成、文件流转、重复运行无副作用。CI 里跑的就是它。

## 已知限制

- 不支持 `.xls`（除非装了 `xlrd`）和带密码的模板
- 模板必须是「一行一个项目/指标、一列一个对象」的二维结构；自由版式需要自己写适配
- 公式不重算，只打重算标记；本机没有 Excel/LibreOffice 也能跑
- 源文件里必须有能和模板项目名对上的信息（项目列或任务名里的关键字）

## License

MIT
