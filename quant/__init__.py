# -*- coding: utf-8 -*-
"""量化分析中间层（quant layer）。

定位：架在 ``report-by-excel`` 之上、分析消费之下的一层「指标 + 口径 + 不确定性」。

    run_case.bat 261105
        └─ 原始数据/<项目>/*.csv  +  每日case总结_*.txt
                 │
                 ▼  ingest（复刻日报口径 + 与 txt 对账）
            quant.db  (SQLite：事实表 / 维度表 / 对账表)
                 │
                 ▼  analyze（基线、Wilson 置信区间、稳健 z、原因漂移、归因）
            report.md / dashboard.html / metrics.json

它不修改上游任何代码，只复用上游产出的文件；下游（BI、飞书推送、LLM 写稿）
只认这一层的表。

入口：``python -m quant --help``

设计取舍：
* 只用标准库（csv / sqlite3 / statistics / math），不引入 pandas、不挑 Python 版本，
  这样才能跟上游 ``python main.py`` 用同一个解释器跑，也能塞进任何定时任务。
* 口径由 :mod:`quant.parsing` 复刻自 ``excelreport.case_summary``，
  并由 :mod:`quant.ingest` 与上游 txt 逐项对账 —— 对不上就记 ERROR，不静默改数。
"""

__version__ = "0.1.0"
__all__ = ["__version__"]
