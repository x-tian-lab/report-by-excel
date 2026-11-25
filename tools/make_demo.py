# -*- coding: utf-8 -*-
"""生成一份脱敏示例数据，并出看板 / 简报。

用途有两个：

1. **README 截图**：公开仓库里不能出现真实业务名和真实数字，截图必须来自这份数据；
2. **新用户试跑**：clone 下来不接自己的数据源，也能看到「有结论的看板」长什么样。

示例数据是合成的（固定随机种子，每次生成完全一样），项目名用「项目A/B/C」，
原因用「分类一/二 × 原因甲/乙/丙」，与 ``config.example.yaml`` 的中性词汇对齐。

跑法::

    python tools/make_demo.py                       # 输出到 docs/demo/
    python tools/make_demo.py --out tmp/demo         # 换目录
    python tools/make_demo.py --days 30              # 改历史长度

产物::

    docs/demo/dashboard.html   单文件看板（截图用）
    docs/demo/brief.md         同一天的简报
    docs/demo/metrics.json     机器可读

示例库只建在内存里，不落盘 —— 免得在你的工作区留下一个「像真数据」的 db 被误用。
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quant import analyze, calendar as cal, render, schema, store  # noqa: E402

END = "2026-11-24"
SEED = 20261124

PROJECTS = [
    ("项目A", "进线", ""),
    ("项目B", "外呼", "妥投"),
    ("项目C", "外呼", "重派"),
]

# (分类, 一级原因, 占比权重)  —— 权重只影响模拟分布，没有业务含义
REASONS = [
    ("分类一", "原因甲", 0.45),
    ("分类一", "原因乙", 0.30),
    ("分类二", "原因丙", 0.17),
    ("分类二", "原因丁", 0.08),
]

# 每个项目的基础盘：质检量、错误率
BASE = {
    "项目A": (46, 0.075),
    "项目B": (30, 0.145),
    "项目C": (19, 0.205),
}

# 报告日故意做坏 / 做好的项目，好让看板上有「恶化」也有「改善」。
# 项目A 单独恶化到 38%，整体才够显著 —— 顺带演示「整体不显著时归因会拒绝分解」。
TODAY_SHOCK = {
    "项目A": (50, 19),   # 38.0% vs 基线 7.5% → 明显变差
    "项目B": (31, 5),    # 16.1% → 持平
    "项目C": (20, 3),    # 15.0% → 改善
}


def weekdays(end: str, days: int) -> list[str]:
    d = date.fromisoformat(end)
    out: list[str] = []
    while len(out) < days:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return sorted(out)


def day_numbers(project: str, rng: random.Random, is_today: bool) -> dict:
    vol_base, rate = BASE[project]
    if is_today and project in TODAY_SHOCK:
        volume, failed = TODAY_SHOCK[project]
    else:
        volume = max(12, int(rng.gauss(vol_base, 5)))
        rate = max(0.0, rng.gauss(rate, 0.015))
        failed = max(0, round(volume * rate))
    optimize = rng.choice([0, 0, 1, 2])
    pending = rng.choice([0, 0, 0, 1, 3])
    if failed + optimize > volume:
        optimize = 0
        failed = min(failed, volume)
    passed = volume - failed - optimize
    records = volume + pending + rng.randint(0, 2)
    return {
        "qc_volume": volume,
        "passed": passed,
        "failed": failed,
        "optimize": optimize,
        "pending": pending,
        "records": records,
        "raw_rows": records + rng.randint(0, 6),
        "business_fail": max(0, failed - 1),
        "infra_fail": 1 if failed else 0,
    }


def build_day(conn, day: str, rng: random.Random) -> None:
    stamp = day[2:4] + day[5:7] + day[8:10]
    is_today = day == END
    day_rows, reason_rows, reason2_rows, recon_rows = [], [], [], []

    total_fail = 0
    for project, side, scene in PROJECTS:
        n = day_numbers(project, rng, is_today)
        total_fail += n["failed"]
        marks = 0
        for category, reason1, weight in REASONS:
            calls = round(n["failed"] * weight)
            if calls <= 0:
                continue
            marks += calls
            reason_rows.append({
                "date": day, "project": project, "category": category,
                "reason1": reason1, "calls": calls, "marks": calls,
            })
            for sub in range(1, min(3, calls) + 1):
                reason2_rows.append({
                    "date": day, "project": project, "category": category,
                    "reason1": reason1, "reason2": f"细项{sub}",
                    "calls": max(1, calls // (sub + 1)),
                })
        day_rows.append({
            "date": day, "stamp": stamp, "project": project,
            "files": 1, **n, "reason_marks": marks,
            "fingerprint": f"demo-{stamp}-{project}",
            "project_dir": f"demo/{stamp}/{project}",
            "ingested_at": f"{day}T18:00:00",
        })
        for metric in ("qc_volume", "passed", "failed", "optimize", "pending"):
            recon_rows.append({
                "date": day, "project": project, "metric": metric,
                "expect": n[metric], "actual": n[metric], "ok": 1,
                "note": "示例数据：对账天然一致",
            })

    family_rows = []
    for project, _side, _scene in PROJECTS:
        row = next(r for r in day_rows if r["project"] == project)
        for language, version, share in (("英语", "新版本", 0.72),
                                         ("西语", "新版本", 0.18),
                                         ("英语", "缓存版本", 0.10)):
            vol = max(1, round(row["qc_volume"] * share))
            family_rows.append({
                "date": day, "project": project, "language": language,
                "version": version, "qc_volume": vol,
                "passed": max(0, vol - round(row["failed"] * share)),
                "failed": round(row["failed"] * share),
                "optimize": 0, "pending": 0,
            })

    store.replace_day(conn, day, {
        "day_project": day_rows,
        "family": family_rows,
        "reason": reason_rows,
        "reason2": reason2_rows,
        "recon": recon_rows,
        "projects": [
            {"project": p, "side": s, "scene": sc, "date": day}
            for p, s, sc in PROJECTS
        ],
    })


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成脱敏示例数据并出看板")
    ap.add_argument("--out", default=str(ROOT / "docs" / "demo"), help="输出目录")
    ap.add_argument("--days", type=int, default=22, help="历史工作日数（含报告日）")
    args = ap.parse_args(argv)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.init_db(conn)
    rng = random.Random(SEED)
    days = weekdays(END, max(args.days, 8))
    for day in days:
        build_day(conn, day, rng)
    conn.commit()

    cal.build(conn, out, stamps=[d[2:4] + d[5:7] + d[8:10] for d in days])

    reg = analyze.metrics_mod.load(ROOT / "quant" / "metrics.yaml")
    brief = analyze.build_brief(conn, END, window=7, registry=reg)
    trend_all = analyze.trend(conn, None, days=20, until=END)
    projects = [r["project"] for r in conn.execute(
        "SELECT DISTINCT project FROM dim_project ORDER BY project")]
    project_trends = {p: analyze.trend(conn, p, days=20, until=END) for p in projects}

    blocks = {"days": len(days), "projects": len(projects)}
    (out / "brief.md").write_text(
        render.render_brief_md(brief, trend_all, project_trends, reg), encoding="utf-8")
    (out / "dashboard.html").write_text(
        render.render_dashboard_html({END: brief}, trend_all, project_trends, blocks, reg),
        encoding="utf-8")
    (out / "metrics.json").write_text(json.dumps({
        "date": END,
        "verdict": brief.verdict,
        "blocked": brief.blocked,
        "qc_volume": brief.qc_volume,
        "failed": brief.failed,
        "fail_rate": round(brief.fail_rate, 6),
        "ci95": [round(brief.ci[0], 6), round(brief.ci[1], 6)],
        "baseline_rate": round(brief.base_rate, 6),
        "delta_pp": round(brief.delta_pp, 3),
        "projects": [
            {"project": p.project, "qc_volume": p.qc_volume, "failed": p.failed,
             "verdict": p.verdict, "delta_pp": round(p.delta_pp, 3)}
            for p in brief.projects
        ],
        "attrib_headline": brief.attrib_headline,
        "note": "示例数据（合成，非真实业务）",
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"示例数据已生成：{out}")
    print(f"  报告日 {END}｜{len(days)} 个工作日｜{len(projects)} 个项目")
    print(f"  裁决 {brief.verdict}｜错误率 {brief.fail_rate:.2%}｜"
          f"基线 {brief.base_rate:.2%}｜Δ {brief.delta_pp:+.2f}pp")
    print(f"  看板 {out / 'dashboard.html'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
