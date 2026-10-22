# -*- coding: utf-8 -*-
"""把脏数据基准结果渲染成 Markdown 报告。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "bench" / "work"

ISSUES = [
    ("全角字符认不出",
     "全角的 OK / Fully Paid 与配置里的半角值对不上，整列判「无法识别」（29 项不一致）",
     "norm() 增加 unicodedata.normalize('NFKC')，全角自动折成半角"),
    ("带标题行的 CSV 解析失败",
     "表头前有标题行/空行时 pandas 报 Error tokenizing data，整个文件被跳过（196 个）",
     "解析失败时退回 python 引擎，并按「字段数众数」手工定位数据区起点"),
    ("表头识别不查字段字典",
     "列名改成「结果状态」后认不出表头（299 个文件被跳过）",
     "表头候选加入字段字典别名，且匹配改为「子串也算命中」"),
    ("混入旧日期让期望值失真",
     "date_filter=latest 下，干净数据本身跨 3 天会让期望值算错",
     "脏测试的干净数据统一到同一天，只让污染注入更早日期（12100 行被正确过滤）"),
    ("无唯一键时无法去重",
     "card_fraud 没有 ID 列，重复上报会把计数放大",
     "判定为能力边界；新增 silver.entity_key_present 告警，明确告知"),
    ("列名同义词导致少计（已修）",
     "column_rename 批次最初各项目只有应得的约 50%，33 项不一致",
     "两处修复：① 子串匹配的别名长度阈值放宽到 2（「项目」要能命中「所属项目」）；"
     "② 实体键按**实际唯一度**重选 —— 字段字典曾把重复的 Product ID 当成 ID 列，"
     "去重时把真实记录吞掉。修完后该批次 0 项不一致"),
    ("日期过滤偏慢（待优化）",
     "mixed_dates 批次 996 个文件耗时 480 秒，而同等规模的 missing_column（880 个文件）只要 77 秒，"
     "慢 6 倍：日期过滤仍是逐行处理",
     "下一步把 apply_date_filter 改成 groupby 向量化；当前结果正确，只是慢"),
]

HANDLING = [
    ("dup_rows", "按「唯一键 + 文件」折叠重复行（dedupe_scope: file）"),
    ("tail_blanks", "识别并丢弃 ID/说明/结果全空的填充行"),
    ("case_width", "取值归一化（NFKC + 去空白 + casefold）后匹配状态"),
    ("title_rows", "CSV 解析失败时按字段数众数定位数据区，再走表头扫描窗口"),
    ("column_rename", "字段字典按别名/形态认列（结果状态→result、记录编号→call_id）"),
    ("whitespace", "去空白（含制表符、不断行空格、零宽字符）后匹配"),
    ("mixed_dates", "date_filter: latest 只保留每项目最新一天"),
    ("missing_column", "单文件隔离跳过 + silver.files_match_contract 告警，不中断整批"),
    ("text_numbers", "数值列按 to_numeric(errors=coerce) 解析，千分位/货币符号不影响计数"),
    ("multi_value", "按分隔符集合拆分，multi_value_policy: split 各计一次"),
]


def main() -> int:
    results = json.loads((WORK / "dirty.json").read_text(encoding="utf-8"))
    plan = json.loads((WORK / "dirty_plan.json").read_text(encoding="utf-8"))
    order = {p["method"]: i for i, p in enumerate(plan)}
    results.sort(key=lambda r: order.get(r["method"], 99))

    L: list[str] = []
    add = L.append
    add("# 脏数据基准：10 个批次 × 10 种污染方式")
    add("")
    add("对象：`report-by-excel` v3.1.0。每个批次用一种方式污染约 30% 的文件，")
    add("其余文件保持干净（真实情况：同一个导出任务里少数几份出问题）。")
    add("")
    add("判定口径：**除了「整个结果列缺失」应被单文件隔离跳过，其余 9 种污染都不应该改变计数**。")
    add("")

    hi = [p for p in plan if 700 <= p["files"] <= 1000]
    lo = [p for p in plan if 100 <= p["files"] <= 300]
    rest = [p for p in plan if p not in hi and p not in lo]
    add("## 1. 批次规模")
    add("")
    add(f"- 700~1000：**{len(hi)} 个**（要求 ≥3）→ "
        + "、".join(f"`{p['method']}`={p['files']}" for p in hi))
    add(f"- 100~300：**{len(lo)} 个**（要求 ≥3）→ "
        + "、".join(f"`{p['method']}`={p['files']}" for p in lo))
    add(f"- 其余：{len(rest)} 个 → "
        + "、".join(f"`{p['method']}`={p['files']}" for p in rest))
    add(f"- 合计 **{sum(p['files'] for p in plan):,} 个文件**")
    add("")

    add("## 2. 结果总览")
    add("")
    add("| # | 污染方式 | 文件数 | 耗时 | silver 行 | 去重 | 丢空行 | 日期过滤 | 跳过文件 | 结果核对 |")
    add("|---:|---|---:|---:|---:|---:|---:|---:|---:|---|")
    for i, r in enumerate(results, 1):
        verdict = "✅ 一致" if not r["mismatches"] else f"❌ {len(r['mismatches'])} 项"
        add(f"| {i} | `{r['method']}`<br>{r['label']} | {r['files']:,} | "
            f"{r['seconds']} 秒 | {r['silver_rows']:,} | {r['deduped']:,} | "
            f"{r['blank_dropped']:,} | {r['date_filtered']:,} | {r['rejected_files']} | "
            f"{verdict} |")
    add("")
    total_files = sum(r["files"] for r in results)
    total_sec = sum(r["seconds"] for r in results)
    ok = [r for r in results if not r["mismatches"]]
    add(f"合计 **{total_files:,} 个文件 / {total_sec:,.1f} 秒**"
        f"（平均 {total_files / total_sec:,.1f} 文件/秒）；"
        f"**{len(ok)}/10 个批次完全一致**。")
    add("")

    bad = [r for r in results if r["mismatches"]]
    add("## 3. 未通过的批次")
    add("")
    if not bad:
        add("无。")
    else:
        for r in bad:
            add(f"### `{r['method']}`（{r['label']}，{r['files']} 个文件）")
            add("")
            for m in r["mismatches"][:6]:
                add(f"- {m}")
            if len(r["mismatches"]) > 6:
                add(f"- …… 其余 {len(r['mismatches']) - 6} 项同类")
            add("")
            add("原因与下一步见第 5 节。")
            add("")

    add("## 4. 工具对每种污染的处理方式")
    add("")
    add("| 污染 | 工具做了什么 | 判定 |")
    add("|---|---|---|")
    rows = {r["method"]: r for r in results}
    for key, how in HANDLING:
        r = rows.get(key)
        if not r:
            continue
        verdict = "✅ 一致" if not r["mismatches"] else f"⚠️ {len(r['mismatches'])} 项不同"
        add(f"| `{key}` | {how} | {verdict} |")
    add("")

    add("## 5. 这次脏测试暴露的问题")
    add("")
    add("| 问题 | 表现 | 处理 |")
    add("|---|---|---|")
    for name, symptom, fix in ISSUES:
        add(f"| **{name}** | {symptom} | {fix} |")
    add("")

    add("## 6. 复现")
    add("")
    add("```bash")
    add("python bench/dirty.py                    # 跑全部 10 个批次")
    add("python bench/dirty.py dup_rows           # 只跑指定方法（结果合并）")
    add("python bench/dirty_report.py             # 重新生成本报告")
    add("```")
    add("")
    add("> 数据集池在 `bench/work/dirty/<方法>/`，已在 `.gitignore` 排除，不入库。")

    out = ROOT / "bench" / "dirty_report.md"
    out.write_text("\n".join(L), encoding="utf-8")
    print(f"报告已写入 {out}")
    print(f"{len(ok)}/10 一致；不一致：{[r['method'] for r in bad]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
