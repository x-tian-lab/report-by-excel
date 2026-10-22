# 变更记录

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
  config.yaml 里（通过 eport.roles 定制报告称呼）。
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
- 新增 eport.roles：报告与告警的称呼配置化。

### 修复

- 扫描时按模板实际结构选择「行标签列/子行标签列」（不再假定 A/B）。
- 原因分组在常见词匹配不到时，用结构推断（锚点行之间含子行的行）。
- --answers 的 JSON 兼容 UTF-8 BOM。
- 空结果值归为「未处理」，不再提示「无法归类」。
