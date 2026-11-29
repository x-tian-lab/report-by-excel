# -*- coding: utf-8 -*-
"""命令行入口：``python -m quant <命令>``。

命令
----
ingest   扫描上游输出目录，重算指标入库，并与日报 txt 对账
report   生成某天的量化简报（Markdown）+ 全量看板（HTML）
trend    在终端打近 N 天序列
attr     归因：把 Δ 拆到原因上（整体效应 / 结构效应）
market   行情侧：fetch 取数入库 / load 读 CSV / report 出简报 / quality 只看检查
check    只看对账结果（口径有没有漂）
sql      直接查指标库（下游/BI 手工取数用）

示例
----
    python -m quant ingest
    python -m quant report --date 2026-11-05
    python -m quant trend --days 14
    python -m quant market fetch --days 120
    python -m quant market report
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import unicodedata
from datetime import date as _date
from pathlib import Path

from . import (__version__, analyze, attrib, calendar as cal, guard, ingest,
               market, market_render as mrender, metrics as metrics_mod,
               render, sources, store)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = REPO_ROOT / "quant" / "data" / "quant.db"
DEFAULT_OUT = REPO_ROOT / "quant" / "out"
DEFAULT_METRICS = REPO_ROOT / "quant" / "metrics.yaml"
DEFAULT_MARKET_METRICS = REPO_ROOT / "quant" / "market_metrics.yaml"


def load_registry(path: str | None = None):
    """读派生指标注册表；没有配置文件就返回空表（功能降级，不报错）。"""
    target = Path(path) if path else DEFAULT_METRICS
    try:
        return metrics_mod.load(target)
    except (ValueError, OSError) as exc:
        print(f"!! 指标注册表读取失败（{target}）：{exc}")
        return []


def _setup_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def _norm_date(value: str | None) -> str | None:
    """接受 2026-11-05 / 20261105 / 261105 / 空（=最新）。"""
    if not value:
        return None
    raw = value.strip().replace("-", "")
    if len(raw) == 6:
        return f"20{raw[:2]}-{raw[2:4]}-{raw[4:6]}"
    if len(raw) == 8:
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    raise ValueError(f"日期格式无法识别：{value}")


def _stamp(value: str) -> str:
    return value.replace("-", "")[2:] if len(value.replace("-", "")) == 8 else value


def _pad(text, width: int) -> str:
    """按显示宽度补空格 —— 中文字符占两格，直接用 ``:<20`` 会错位。"""
    s = str(text)
    used = sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)
    return s + " " * max(0, width - used)


def _pp(value: float, digits: int = 1) -> str:
    """带符号 pp；-0.0 归一成 0.0。"""
    v = round(float(value), digits)
    if v == 0:
        v = 0.0
    return f"{v:+.{digits}f}"


NO_LEAD = "，。、；：！？%）」』】,.;:!?)"

def _wrap(text, width: int) -> list[str]:
    """按显示宽度折行（中文占两格）。

    断点不能落在标点上，否则会出现「（跟随整体」/「，硬）」这种把词拆开的行。
    遇到行首是标点时，把标点往前推一行。
    """
    s = str(text)
    n = len(s)
    lines: list[str] = []
    start = 0
    while start < n:
        used = 0
        end = start
        while end < n:
            used += 2 if unicodedata.east_asian_width(s[end]) in "WF" else 1
            if used > width:
                break
            end += 1
        if end >= n:
            lines.append(s[start:])
            break
        cut = end
        while cut < n and s[cut] in NO_LEAD:
            cut += 1
        if cut >= n:
            lines.append(s[start:])
            break
        lines.append(s[start:cut])
        start = cut
    # 数字和单位不能拆行：下一行以 pp / % 开头时，把它拉回上一行
    for i in range(1, len(lines)):
        for unit in ("pp", "%"):
            if lines[i].startswith(unit):
                lines[i - 1] += unit
                lines[i] = lines[i][len(unit):].lstrip()
                break
    return [ln for ln in lines if ln] or [""]


SHORT_VERDICT = {
    "改善": "好转",
    "恶化(显著)": "明显变差",
    "恶化(不显著)": "略差",
    "持平": "正常",
    "差异不显著": "正常",
    "样本不足": "样本少",
    "结论阻断": "数据不可用",
}


def _rel(path) -> str:
    """仓库内的路径显示成相对路径，终端里好读也好复制。"""
    try:
        return str(Path(path).resolve().relative_to(REPO_ROOT))
    except (ValueError, OSError):
        return str(path)


def _console_summary(brief, files: dict, width: int = 60) -> str:
    """终端摘要：只给「结论 + 下一步」，完整 Markdown 走文件。

    以前把整份 Markdown 打到终端，182 行刷屏，看完还得往上翻才知道文件在哪。
    摘要的取舍标准是：**一个没跑过这工具的人，看完这一屏要知道今天行不行、下一步点哪**。
    所以不用符号前缀（Windows 终端字体不一定认），靠排版分组；判词也换成白话。
    """
    v = brief.plain or {"level": "mute", "head": "", "sub": ""}
    out = [f"量化简报 · {brief.date}", "─" * width]
    for line in _wrap(v["head"], width):
        out.append(line)
    if v["sub"]:
        for line in _wrap(v["sub"], width - 2):
            out.append("  " + line)
    out.append("")

    qa = brief.qa or {}
    if brief.blocked:
        first = (qa.get("failed_errors") or ["质量检查未通过"])[0]
        out.append(f"数据：{first} —— 这版结论不能用")
    elif brief.recon_bad:
        out.append(f"数据：与日报对账有 {len(brief.recon_bad)} 项不一致，先查口径")
    else:
        out.append("数据：与上游日报逐项对账一致")
    out.append("")

    if brief.projects:
        out.append("分项目")
        out.append("  " + _pad("项目", 20) + _pad("质检量", 8) + _pad("不通过", 8)
                   + _pad("错误率", 9) + _pad("基线", 9) + "判断")
        for p in brief.projects:
            base = f"{p.base_rate * 100:.2f}%" if p.base_volume else "无基线"
            judge = "无基线" if not p.base_volume else SHORT_VERDICT.get(p.verdict, p.verdict)
            out.append("  " + _pad(p.project, 20) + _pad(p.qc_volume, 8)
                       + _pad(p.failed, 8) + _pad(f"{p.fail_rate * 100:.2f}%", 9)
                       + _pad(base, 9) + judge)
        if any(p.base_volume and p.verdict in ("正常", "持平", "差异不显著")
               for p in brief.projects):
            out.append("  · 「正常」= 和基线的差异在统计误差内，不等于没问题")
        out.append("")

    headline = brief.attrib_headline
    has_attr = bool(headline) and headline != attrib.NO_ATTR
    if has_attr:
        out.append("归因（差在哪个原因上）")
        for line in _wrap(headline, width - 2):
            out.append("  " + line)
        out.append("")
    else:
        note = attrib.no_attr_note([p.attrib for p in brief.projects if p.attrib is not None])
        if note:
            out.append("归因")
            for line in _wrap(note, width - 2):
                out.append("  " + line)
            out.append("")

    out.append("下一步")
    out.append(f"  > 看板（双击即开）  {files['html']}")
    out.append(f"  > 完整简报          {files['md']}")
    out.append(f"  > 机器可读 JSON     {files['json']}")
    if has_attr:
        out.append("  > 只看归因          run_quant.bat attr")
    return "\n".join(out)


# ------------------------------------------------------------------ ingest
def cmd_ingest(args: argparse.Namespace) -> int:
    root = Path(args.root) if args.root else ingest.default_root(REPO_ROOT)
    only = None
    if args.dates:
        only = [_stamp(_norm_date(d) or d) for d in args.dates.split(",") if d.strip()]
    print(f"源目录：{root}")
    print(f"指标库：{args.db}")
    result = ingest.run_ingest(root, Path(args.db), only=only, rebuild=args.rebuild)

    with contextlib.closing(store.connect(Path(args.db))) as conn:
        calinfo = cal.build(conn, root)

    print(f"\n入库 {result.days} 天 / {result.projects} 个项目·日")
    print(f"日历 {calinfo['days']} 天：有数 {calinfo['exported']}、"
          f"工作日缺口 {calinfo['missing_weekday']}、周末 {calinfo['weekend_gap']}")
    if result.skipped:
        print("跳过：")
        for line in result.skipped[:10]:
            print(f"  - {line}")
    if result.recon_bad:
        print(f"\n!! 与日报对账不一致 {len(result.recon_bad)} 项：")
        for line in result.recon_bad[:20]:
            print(f"  - {line}")
        print("   口径可能被上游改过 —— 先对齐再出结论。")
    else:
        print("对账：全部一致 ✓")
    print(f"run_id：{result.run_id}")
    return 0 if not result.recon_bad else 1


# ------------------------------------------------------------------ report
def cmd_report(args: argparse.Namespace) -> int:
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        target = _norm_date(args.date) or store.latest_date(conn)
        if not target:
            print("指标库是空的，先跑 `python -m quant ingest`")
            return 2
        reg = load_registry(args.metrics)
        brief = analyze.build_brief(conn, target, window=args.window, registry=reg)
        trend_all = analyze.trend(conn, None, days=args.days, until=target)
        projects = [r["project"] for r in conn.execute("SELECT DISTINCT project FROM dim_project ORDER BY project")]
        project_trends = {p: analyze.trend(conn, p, days=args.days, until=target) for p in projects}
        meta = {
            "days": conn.execute("SELECT COUNT(DISTINCT date) c FROM fact_day_project").fetchone()["c"],
            "projects": len(projects),
        }

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    md = render.render_brief_md(brief, trend_all, project_trends, reg)
    md_path = out_dir / f"brief_{target}.md"
    md_path.write_text(md, encoding="utf-8")

    html_path = out_dir / f"dashboard_{target}.html"
    html_path.write_text(
        render.render_dashboard_html({target: brief}, trend_all, project_trends, meta, reg),
        encoding="utf-8",
    )
    # 再存一份固定名，方便外部脚本/书签永远指向「最新」
    latest_path = out_dir / "dashboard.html"
    latest_path.write_text(html_path.read_text(encoding="utf-8"), encoding="utf-8")

    payload = {
        "date": target,
        "verdict": brief.verdict,
        "blocked": brief.blocked,
        "quality": brief.qa,
        "qc_volume": brief.qc_volume,
        "failed": brief.failed,
        "fail_rate": round(brief.fail_rate, 6),
        "fail_rate_ci95": [round(brief.ci[0], 6), round(brief.ci[1], 6)],
        "baseline_rate": round(brief.base_rate, 6),
        "delta_pp": round(brief.delta_pp, 3),
        "pending": brief.pending,
        "same_weekday": brief.same_weekday,
        "attrib_headline": brief.attrib_headline,
        "project_split": {
            "verdict": brief.project_split.get("verdict", ""),
            "delta_pp": round(brief.project_split.get("delta_pp", 0.0), 3),
            "residual_pp": round(brief.project_split.get("residual_pp", 0.0), 4),
            "items": [
                {"project": s.project, "today_failed": s.today_failed,
                 "base_failed": s.base_failed, "contrib_pp": round(s.contrib_pp, 3),
                 "share_of_delta": round(s.share_of_delta, 4)}
                for s in brief.project_split.get("items", [])
            ],
        },
        "calendar_gaps": [g["date"] for g in brief.calendar_gaps],
        "recon_failures": brief.recon_bad,
        "notes": brief.notes,
        "checks": [
            {"name": c.name, "severity": c.severity, "passed": c.passed,
             "message": c.message, "details": c.details}
            for c in brief.checks
        ],
        "projects": [
            {
                "project": p.project,
                "qc_volume": p.qc_volume,
                "failed": p.failed,
                "fail_rate": round(p.fail_rate, 6),
                "ci95": [round(p.ci[0], 6), round(p.ci[1], 6)],
                "baseline_rate": round(p.base_rate, 6),
                "delta_pp": round(p.delta_pp, 3),
                "same_weekday": {"date": p.sw_date,
                                 "rate": None if p.sw_rate is None else round(p.sw_rate, 6),
                                 "delta_pp": None if p.sw_delta_pp is None else round(p.sw_delta_pp, 3)},
                "robust_z": None if p.z is None else round(p.z, 3),
                "verdict": p.verdict,
                "contrib": round(p.contrib, 4),
                "cusum": {"triggered": p.cusum.get("triggered", False),
                          "score": p.cusum.get("score", 0.0),
                          "text": p.cusum_text},
                "derived": {k: (None if v is None else round(v, 6))
                            for k, v in p.derived.items()},
                "reasons": [
                    {"category": s.category, "reason1": s.reason1, "calls": s.calls,
                     "share": round(s.share, 4), "base_share": round(s.base_share, 4),
                     "delta_pp": round(s.delta_pp, 2)}
                    for s in p.reasons
                ],
                "families": p.families,
                "attrib": None if p.attrib is None else {
                    "verdict": p.attrib.verdict,
                    "direction": p.attrib.direction,
                    "headline": p.attrib.headline,
                    "note": p.attrib.note,
                    "delta_pp": round(p.attrib.delta_pp, 3),
                    "explained_pp": round(p.attrib.explained_pp, 3),
                    "residual_pp": round(p.attrib.residual_pp, 4),
                    "label_coverage": round(p.attrib.label_coverage, 4),
                    "items": [
                        {"category": i.category, "reason1": i.reason1, "kind": i.kind,
                         "confidence": i.confidence,
                         "contrib_pp": round(i.contrib_pp, 3),
                         "level_pp": round(i.level_pp, 3),
                         "mix_pp": round(i.mix_pp, 3),
                         "today_calls": i.today_calls, "base_calls": i.base_calls,
                         "today_share": round(i.today_share, 4),
                         "base_share": round(i.base_share, 4)}
                        for i in p.attrib.items
                    ],
                },
            }
            for p in brief.projects
        ],
    }
    json_path = out_dir / f"metrics_{target}.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 看板指向固定名 dashboard.html，跟 run_quant.bat 自动打开的是同一个文件，
    # 避免终端报一个名字、双击打开另一个。带日期的副本留着归档。
    print(_console_summary(brief, {
        "md": _rel(md_path), "html": _rel(latest_path), "json": _rel(json_path),
    }))
    if args.print_md:
        print("\n" + "=" * 64)
        print(md)
    if args.print_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 1 if brief.blocked else 0


# ------------------------------------------------------------------ trend
def cmd_trend(args: argparse.Namespace) -> int:
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        rows = analyze.trend(conn, args.project, days=args.days)
    if not rows:
        print("没有数据")
        return 2
    head = f"{'日期':<12}{'质检量':>8}{'不通过':>8}{'错误率':>9}{'95%CI':>20}{'环比':>10}"
    print(f"\n{args.project or '全部项目'}")
    print(head)
    print("-" * 70)
    for r in rows:
        ci = f"{r['ci'][0]*100:.1f}~{r['ci'][1]*100:.1f}%"
        wow = "" if r["wow_pp"] is None else f"{r['wow_pp']:+.2f}pp"
        print(f"{r['date']:<12}{r['qc_volume']:>8}{r['failed']:>8}"
              f"{r['fail_rate']*100:>8.2f}%{ci:>20}{wow:>10}")
    return 0


# ------------------------------------------------------------------ check
def cmd_check(args: argparse.Namespace) -> int:
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        summary = store.recon_summary(conn)
        bad = store.recon_failures(conn)
    print(f"对账项 {summary['total']} 条：一致 {summary['ok']}，不一致 {summary['bad']}")
    if not bad:
        print("口径与上游日报一致 ✓")
        return 0
    print(f"\n{'日期':<12}{'项目':<20}{'指标':<16}{'日报':>8}{'重算':>8}")
    print("-" * 68)
    for row in bad[:40]:
        print(f"{row['date']:<12}{row['project']:<20}{row['metric']:<16}"
              f"{row['expect']:>8}{row['actual']:>8}")
    return 1


# ------------------------------------------------------------------ verify
def cmd_verify(args: argparse.Namespace) -> int:
    """前视偏差自检：全库 vs 截断到当天的库，必须算出一模一样的结果。"""
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        reg = load_registry(args.metrics)
        if args.date:
            targets = [_norm_date(args.date)]
        else:
            targets = [d for d in store.dates(conn)][-args.last:]
        bad = 0
        for target in targets:
            try:
                res = guard.verify(conn, target, days=args.days, reg=reg)
            except ValueError as exc:
                print(f"{target}: 跳过（{exc}）")
                continue
            if res["ok"]:
                print(f"{target}: 无前视偏差 ✓（比对 {res['checked']} 项）")
            else:
                bad += 1
                print(f"{target}: !! 发现 {len(res['diffs'])} 处前视偏差")
                for diff in res["diffs"][:10]:
                    print(f"    {diff['key']}: 全库={diff['full']} 截断={diff['sliced']}")
    print("-" * 60)
    print("全部通过：给任何一天出简报，都只用那天及之前的数据" if not bad
          else f"!! {bad} 天存在前视偏差，说明某处查询绕过了 as_of 边界")
    return 0 if not bad else 1


# ------------------------------------------------------------------ calendar
def cmd_calendar(args: argparse.Namespace) -> int:
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        rows = conn.execute(
            "SELECT * FROM dim_calendar ORDER BY date"
        ).fetchall()
    if not rows:
        print("日历为空，先跑 ingest")
        return 2
    mark = {"exported": "✓", "weekend_gap": "·", "missing_weekday": "!"}
    line = []
    for r in rows:
        line.append(f"{r['date'][5:]}{mark.get(r['status'], '?')}")
        if len(line) == 10:
            print("  ".join(line))
            line = []
    if line:
        print("  ".join(line))
    tally = {s: sum(1 for r in rows if r["status"] == s) for s in mark}
    print("-" * 60)
    print(f"有数 {tally['exported']} 天 · 周末 {tally['weekend_gap']} 天 · "
          f"工作日缺口 {tally['missing_weekday']} 天")
    if tally["missing_weekday"]:
        print("工作日缺口（应出未出）：")
        for r in rows:
            if r["status"] == "missing_weekday":
                print(f"  - {r['date']}（周{'一二三四五六日'[r['weekday']]}）")
    return 0


# ------------------------------------------------------------------ attr
def cmd_attr(args: argparse.Namespace) -> int:
    """归因：把 Δ 拆到原因上（shift-share 双重分解）。"""
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        target = _norm_date(args.date) or store.latest_date(conn)
        if not target:
            print("指标库是空的，先跑 `python -m quant ingest`")
            return 2

        if args.project:
            projects = [args.project]
        else:
            projects = [r["project"] for r in
                        conn.execute("SELECT DISTINCT project FROM dim_project ORDER BY project")]

        print(f"\n{target}　基线窗口 {args.window} 个有数日")
        print("=" * 88)
        skipped: list[str] = []
        shown_notes: set[str] = set()
        for name in projects:
            try:
                a = attrib.decompose(conn, target, name, window=args.window)
            except ValueError:
                # 当天没这个项目的数据 —— 攒起来最后一行说明，别每个项目刷一条
                skipped.append(name)
                continue
            head = (f"{a.today_rate * 100:.2f}% / 基线 {a.base_rate * 100:.2f}%，"
                    f"Δ {a.delta_pp:+.2f}pp")
            print(f"\n{name}　{a.verdict}（{head}）")
            if not a.decomposable:
                # 三个项目同一句理由，说一遍就够
                if a.note not in shown_notes:
                    print(f"  {a.note}")
                    shown_notes.add(a.note)
                continue
            print("  " + _pad("原因", 22) + _pad("今日通话", 10) + _pad("贡献", 10)
                  + _pad("整体效应", 10) + _pad("结构效应", 10) + _pad("占比", 14)
                  + _pad("判断", 12) + "样本")
            print("  " + "-" * 86)
            for i in a.items[:args.top]:
                contrib = _pp(i.contrib_pp) + "pp"
                print("  " + _pad(i.reason1, 22) + _pad(i.today_calls, 10)
                      + _pad(contrib, 10) + _pad(_pp(i.level_pp), 10)
                      + _pad(_pp(i.mix_pp), 10)
                      + _pad(i.share_text, 14) + _pad(i.kind, 12) + i.confidence)
            cov = a.label_coverage
            cov_text = f"{cov * 100:.0f}%"
            if cov > 1.0:
                cov_text += "（多标签重复计）"
            print(f"  合计 {_pp(a.explained_pp, 2)}pp ＝ Δ {_pp(a.delta_pp, 2)}pp"
                  f"（残差 {_pp(a.residual_pp, 2)}pp，标记覆盖 {cov_text}）")
            if a.note:
                print(f"  注：{a.note}")

        if skipped:
            print(f"\n跳过（当天没有这些项目的数据）：{'、'.join(skipped)}")

        if not args.project:
            split = attrib.project_split(conn, target, window=args.window)
            print(f"\n项目层（{split['verdict']}，整体 Δ {split['delta_pp']:+.2f}pp）")
            print("  " + _pad("项目", 22) + _pad("今日不通过", 12) + _pad("基线不通过", 12)
                  + _pad("贡献", 12) + "占总 Δ")
            print("  " + "-" * 66)
            for s in split["items"]:
                pct = round(s.share_of_delta * 100)
                share = "—" if abs(pct) < 1 else f"{pct:+d}%"
                print("  " + _pad(s.project, 22) + _pad(s.today_failed, 12)
                      + _pad(s.base_failed, 12) + _pad(f"{_pp(s.contrib_pp, 2)}pp", 12)
                      + share)
            print(f"  残差 {_pp(split['residual_pp'], 2)}pp")
    return 0


# ------------------------------------------------------------------ market
def cmd_market_fetch(args: argparse.Namespace) -> int:
    """取行情 → 入库 → （默认）顺手出简报。一条命令跑完，才叫全流程。"""
    symbols = sources.parse_symbols(args.symbols)
    raw_dir = Path(args.db).parent / "raw" / args.source
    print(f"数据源：{args.source}　标的 {len(symbols)} 个　每只约 {args.days} 根日线")
    report = sources.pull(symbols, days=args.days, source=args.source, raw_dir=raw_dir)
    with contextlib.closing(store.connect(Path(args.db))) as conn:
        stat = market.store(conn, report)
        latest = market.last_final_date(conn)
    print(f"入库 {stat['bars']} 根 K 线 / {stat['symbols']} 个标的")
    if report.note:
        print(f"!! {report.note}")
    if report.failures:
        print(f"!! {len(report.failures)} 个标的没取到：")
        for sym, why in report.failures[:5]:
            print(f"   - {sym}: {why}")
    print(f"最新已收盘交易日：{latest}")

    if args.no_report:
        print("\n下一步：python -m quant market report")
        return 0 if not report.failures else 1
    return cmd_market_report(args)


def cmd_market_load(args: argparse.Namespace) -> int:
    """从本地 CSV 导入（离线重放 / 换源兜底），走的是与 API 相同的入库路径。"""
    report = sources.load_csv([Path(f) for f in args.files])
    with contextlib.closing(store.connect(Path(args.db))) as conn:
        stat = market.store(conn, report)
    print(f"读入 {stat['symbols']} 个标的 / {stat['bars']} 根 K 线（源：csv）")
    for sym, why in report.failures:
        print(f"!! {sym}: {why}")
    if args.no_report:
        return 0
    return cmd_market_report(args)


def cmd_market_report(args: argparse.Namespace) -> int:
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        reg = metrics_mod.load(Path(args.metrics), base_columns=metrics_mod.BAR_COLUMNS)
        brief = market.build_brief(conn, _norm_date(args.date), registry=reg)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / f"market_brief_{brief.date}.md"
    md_path.write_text(mrender.render_md(brief), encoding="utf-8")
    html_path = out_dir / f"market_{brief.date}.html"
    html_path.write_text(mrender.render_html(brief), encoding="utf-8")
    latest_path = out_dir / "market_dashboard.html"      # 固定名，跟 bat 打开的是同一个
    latest_path.write_text(html_path.read_text(encoding="utf-8"), encoding="utf-8")

    payload = {
        "date": brief.date,
        "blocked": brief.blocked,
        "intraday": brief.intraday,
        "intraday_at": brief.intraday_at,
        "headline": brief.headline,
        "sub": brief.sub,
        "advancers": brief.advancers,
        "decliners": brief.decliners,
        "flats": brief.flats,
        "median_pct": round(brief.median_pct, 4),
        "symbols": [
            {
                "symbol": s.symbol, "name": s.name, "kind": s.kind,
                "close": s.close, "pct_chg": round(s.pct_chg, 4),
                "ret5": None if s.ret5 is None else round(s.ret5 * 100, 4),
                "ret20": None if s.ret20 is None else round(s.ret20 * 100, 4),
                "dev20": None if s.dev20 is None else round(s.dev20 * 100, 4),
                "vol20_ann": None if s.vol20 is None else round(s.vol20 * 100, 4),
                "dd60": None if s.dd60 is None else round(s.dd60 * 100, 4),
                "vol_ratio5": None if s.vr5 is None else round(s.vr5, 4),
                "robust_z": None if s.z is None else round(s.z, 3),
                "verdict": s.verdict, "note": s.note,
            }
            for s in brief.stats
        ],
        "checks": [
            {"check": c.check, "level": c.level, "ok": c.ok,
             "symbol": c.symbol, "detail": c.detail}
            for c in brief.checks
        ],
    }
    json_path = out_dir / f"market_{brief.date}.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(mrender.console_summary(brief, {
        "html": _rel(latest_path), "md": _rel(md_path), "json": _rel(json_path),
    }))
    if args.print_md:
        print("\n" + "=" * 64)
        print(mrender.render_md(brief))
    return 1 if brief.blocked else 0


def cmd_market_quality(args: argparse.Namespace) -> int:
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        checks = market.quality(conn, persist=True)
        last_day = market.last_final_date(conn)
    bad = [c for c in checks if not c.ok]
    print(f"\n行情数据检查（{last_day}）")
    print("=" * 78)
    for c in checks:
        mark = "✓" if c.ok else ("✗" if c.level == "error" else "!")
        print(f"  {mark} {c.symbol:<12}{c.label:<32}{c.detail}")
    print("-" * 78)
    print(f"共 {len(checks)} 项，未通过 {len(bad)} 项"
          f"（error {sum(1 for c in bad if c.level == 'error')}）")
    return 0


# ------------------------------------------------------------------ sql
def cmd_sql(args: argparse.Namespace) -> int:
    with contextlib.closing(store.open_db(Path(args.db))) as conn:
        try:
            cur = conn.execute(args.query)
        except Exception as exc:
            print(f"SQL 出错：{exc}")
            return 2
        if cur.description is None:
            conn.commit()
            print("OK")
            return 0
        cols = [d[0] for d in cur.description]
        print("  ".join(f"{c:<14}" for c in cols))
        print("-" * (16 * len(cols)))
        for row in cur.fetchall():
            print("  ".join(f"{str(v)[:14]:<14}" for v in row))
        return 0


# ------------------------------------------------------------------ 入口
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="quant",
        description="量化分析中间层：把每日 case 总结之上的一层指标、口径与不确定性。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--version", action="version", version=f"quant {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("ingest", help="摄取上游输出并入库（含对账）")
    p.add_argument("--root", help="上游输出根目录（默认取 config.yaml 的 case_summary.output_root）")
    p.add_argument("--db", default=str(DEFAULT_DB), help="指标库路径")
    p.add_argument("--dates", help="只跑指定日期，逗号分隔，如 261105,261124")
    p.add_argument("--rebuild", action="store_true", help="删库重建")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("report", help="出简报 + 看板")
    p.add_argument("--date", help="日期，2026-11-05 / 20261105 / 261105；默认最新")
    p.add_argument("--window", type=int, default=7, help="基线窗口（有数的天数），默认 7")
    p.add_argument("--days", type=int, default=14, help="趋势图天数，默认 14")
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录")
    p.add_argument("--metrics", default=str(DEFAULT_METRICS), help="派生指标注册表")
    p.add_argument("--print", dest="print_md", action="store_true",
                   help="把完整 Markdown 简报打到终端（默认只打摘要）")
    p.add_argument("--json", dest="print_json", action="store_true", help="同时打印机器可读 JSON")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("verify", help="前视偏差自检（全库 vs 截断库）")
    p.add_argument("--date", help="只查这一天；默认查最近 N 天")
    p.add_argument("--last", type=int, default=8, help="默认检查最近几天，默认 8")
    p.add_argument("--days", type=int, default=14, help="趋势窗口")
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.add_argument("--metrics", default=str(DEFAULT_METRICS))
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("calendar", help="看日期轴与缺口")
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.set_defaults(func=cmd_calendar)

    p = sub.add_parser("attr", help="归因：把 Δ 拆到原因上（shift-share）")
    p.add_argument("--date", help="日期；默认最新")
    p.add_argument("--project", help="只归因某个项目；默认全部")
    p.add_argument("--window", type=int, default=7, help="基线窗口（有数天数），默认 7")
    p.add_argument("--top", type=int, default=6, help="每个项目显示几条原因，默认 6")
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.set_defaults(func=cmd_attr)

    p = sub.add_parser("trend", help="终端看趋势")
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--project", help="只看某个项目")
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.set_defaults(func=cmd_trend)

    p = sub.add_parser("check", help="只看对账结果")
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("sql", help="直接查指标库")
    p.add_argument("query", help="SELECT 语句")
    p.add_argument("--db", default=str(DEFAULT_DB))
    p.set_defaults(func=cmd_sql)

    # 行情侧：market <fetch|load|report|quality>
    p = sub.add_parser("market", help="行情侧：取数 / 入库 / 出简报")
    mkt = p.add_subparsers(dest="action", required=True)

    def _common(q) -> None:
        q.add_argument("--db", default=str(DEFAULT_DB))
        q.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录")
        q.add_argument("--metrics", default=str(DEFAULT_MARKET_METRICS),
                       help="行情指标注册表")
        q.add_argument("--date", help="交易日；默认最后一个已收盘日")
        q.add_argument("--print", dest="print_md", action="store_true",
                       help="把完整 Markdown 打到终端")
        q.add_argument("--no-report", action="store_true",
                       help="只取数/入库，不出简报")

    q = mkt.add_parser("fetch", help="从公开行情接口取日线并入库（默认顺带出简报）")
    q.add_argument("--symbols", default=",".join(sources.DEFAULT_SYMBOLS),
                   help="逗号分隔，如 600519.SH,000300.SH")
    q.add_argument("--days", type=int, default=250, help="每只标的取多少根日线")
    q.add_argument("--source", default="eastmoney", choices=sorted(sources.SOURCES))
    _common(q)
    q.set_defaults(func=cmd_market_fetch)

    q = mkt.add_parser("load", help="从本地 CSV 导入（离线重放 / 换源兜底）")
    q.add_argument("files", nargs="+", help="CSV 路径，可多个")
    _common(q)
    q.set_defaults(func=cmd_market_load)

    q = mkt.add_parser("report", help="出行情简报 + 看板")
    _common(q)
    q.set_defaults(func=cmd_market_report)

    q = mkt.add_parser("quality", help="只看行情数据检查")
    q.add_argument("--db", default=str(DEFAULT_DB))
    q.set_defaults(func=cmd_market_quality)

    return parser


def main(argv: list[str] | None = None) -> int:
    _setup_stdout()
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except FileNotFoundError as exc:
        print(f"!! {exc}")
        return 2
    except ValueError as exc:
        print(f"!! {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
