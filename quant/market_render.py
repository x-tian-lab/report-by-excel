# -*- coding: utf-8 -*-
"""行情侧渲染：终端摘要 / Markdown / 单文件看板。

与质检看板同一套视觉语言（结论条 → 指标卡 → 明细表 → 质量闸门 → 页脚），
但配色遵守 A 股习惯：**涨=红、跌=绿**。这点不能照搬欧美的绿涨红跌，
否则业务方第一眼就会看反。

图全部手写 SVG：不引 CDN、不引 JS 库，双击就能看，丢进邮件/群里也不会白屏。
"""

from __future__ import annotations

import html
import math
from datetime import datetime

from . import measures as M
from .market import CHECK_LABELS

C_BG = "#ffffff"
C_INK = "#1f2937"
C_MUTED = "#6b7280"
C_LINE = "#e5e7eb"
C_ACCENT = "#2563eb"
C_UP = "#dc2626"        # 涨（红）
C_DOWN = "#059669"      # 跌（绿）
C_WARN = "#d97706"
C_CARD = "#f9fafb"

PALETTE = ["#2563eb", "#dc2626", "#059669", "#d97706", "#7c3aed",
           "#0891b2", "#be123c", "#4d7c0f"]

LEVEL_CLASS = {"bad": "bad", "ok": "ok", "mute": "mute", "warn": "warn"}


def _sign_cls(value: float | None) -> str:
    if value is None or abs(value) < 0.005:
        return "mute"
    return "bad" if value > 0 else "ok"      # bad=红=涨，ok=绿=跌（CSS 命名沿用质检侧）


def _group_checks(failed: list) -> list[tuple[str, str, str, str]]:
    """同一个问题在 8 个标的上都出现时合成一行，否则看板会被 8 行同样的话刷满。"""
    order: list[tuple[str, str, str]] = []
    groups: dict[tuple[str, str, str], list[str]] = {}
    for c in failed:
        key = (c.check, c.level, c.detail)
        if key not in groups:
            groups[key] = []
            order.append(key)
        if c.symbol:
            groups[key].append(c.symbol)
    out = []
    for key in order:
        check, level, detail = key
        syms = groups[key]
        where = "全部标的" if len(syms) > 1 else (syms[0] if syms else "—")
        if len(syms) > 1:
            where = f"{len(syms)} 个标的"
        out.append((check, level, where, detail))
    return out


def _pct(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:+.{digits}f}%"


def _num(value: float | None, digits: int = 2) -> str:
    """价格/点位。不加「万」单位 —— 指数 10400 点是点位不是金额，写成 1.04万 会看错。"""
    return "—" if value is None else f"{value:,.{digits}f}"


def _ratio(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def _spark(closes: list[float], width: int = 88, height: int = 22,
           color: str = C_ACCENT) -> str:
    """行内迷你走势：只看形状，不看绝对值，所以纵轴按自身区间拉伸。"""
    if len(closes) < 2:
        return ""
    lo, hi = min(closes), max(closes)
    span = hi - lo or 1
    step = width / (len(closes) - 1)
    pts = " ".join(
        f"{i * step:.1f},{height - 2 - (c - lo) / span * (height - 4):.1f}"
        for i, c in enumerate(closes))
    return (f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}" '
            f'height="{height}" role="img" aria-label="近期走势">'
            f'<polyline points="{pts}" fill="none" stroke="{color}" '
            f'stroke-width="1.5" stroke-linejoin="round"/></svg>')


def _normalized(series: dict[str, list[float | None]], width: int = 660, height: int = 220) -> str:
    """归一化走势：每个标的以首个正收盘价 = 100，支持公共日期轴对齐与缺失断点。"""
    rebased: dict[str, list[float | None]] = {}
    for k, vals in series.items():
        base = next((c for c in vals if c is not None and math.isfinite(c) and c > 0), None)
        if base is None:
            continue
        pts_norm = [(c / base * 100.0) if (c is not None and math.isfinite(c) and c > 0) else None
                    for c in vals]
        if sum(1 for p in pts_norm if p is not None) >= 2:
            rebased[k] = pts_norm
    if not rebased:
        return '<p class="muted">暂无序列</p>'

    all_vals = [x for v in rebased.values() for x in v if x is not None]
    lo, hi = min(all_vals), max(all_vals)
    pad = max(0.6, (hi - lo) * 0.08)
    lo, hi = lo - pad, hi + pad

    pad_l, pad_r, pad_t, pad_b = 40, 110, 10, 22
    inner_w, inner_h = width - pad_l - pad_r, height - pad_t - pad_b

    def y(v: float) -> float:
        return pad_t + inner_h - (v - lo) / (hi - lo) * inner_h

    grid = []
    for k in range(5):
        v = lo + (hi - lo) * k / 4
        gy = y(v)
        grid.append(f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{width - pad_r}" y2="{gy:.1f}" '
                    f'stroke="{C_LINE}"/>')
        grid.append(f'<text x="{pad_l - 6}" y="{gy + 3.5:.1f}" text-anchor="end" '
                    f'font-size="9" fill="{C_MUTED}">{v:.0f}</text>')

    lines, legend = [], []
    for i, (name, vals) in enumerate(rebased.items()):
        color = PALETTE[i % len(PALETTE)]
        step = inner_w / max(len(vals) - 1, 1)
        path_cmds: list[str] = []
        in_seg = False
        for j, v in enumerate(vals):
            if v is None:
                in_seg = False
                continue
            cmd = "L" if in_seg else "M"
            path_cmds.append(f"{cmd}{pad_l + j * step:.1f},{y(v):.1f}")
            in_seg = True
        if path_cmds:
            lines.append(f'<path d="{" ".join(path_cmds)}" fill="none" stroke="{color}" '
                         f'stroke-width="1.7" stroke-linejoin="round" opacity="0.92"/>')
        ly = 14 + i * 13
        legend.append(f'<rect x="{width - pad_r + 8}" y="{ly - 6}" width="8" height="8" '
                      f'fill="{color}" rx="2"/>')
        legend.append(f'<text x="{width - pad_r + 21}" y="{ly + 1.5}" font-size="9.5" '
                      f'fill="{C_MUTED}">{html.escape(name, quote=True)}</text>')

    return f"""<figure class="chart">
<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img">
  {''.join(grid)}
  {''.join(lines)}
  {''.join(legend)}
</svg>
</figure>"""


# ------------------------------------------------------------------ Markdown
def render_md(brief) -> str:
    lines = [
        f"# 行情简报 · {brief.date}",
        "",
        f"> {brief.headline}　|　{brief.sub}",
        "",
        f"> 数据：{len(brief.stats)} 个标的 · "
        f"{'有 error，结论不可用' if brief.blocked else '检查通过'}"
        + (f"（{brief.intraday_at} 的 K 线还在盘中，未计入收盘统计）" if brief.intraday else ""),
        "",
    ]

    lines += ["## 1. 分标的", "",
              "| 标的 | 代码 | 收盘 | 今日 | 近 5 日 | 近 20 日 | 距 20 日线 | 量比 | 距 60 日高 | 20 日波动 | 判断 |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    for s in brief.stats:
        lines.append(
            f"| {s.name or s.symbol} | {s.symbol} | {_num(s.close)} | {_pct(s.pct_chg)} | "
            f"{_pct(None if s.ret5 is None else s.ret5 * 100)} | "
            f"{_pct(None if s.ret20 is None else s.ret20 * 100)} | "
            f"{_pct(None if s.dev20 is None else s.dev20 * 100)} | {_ratio(s.vr5)} | "
            f"{_pct(None if s.dd60 is None else s.dd60 * 100)} | "
            f"{_pct(None if s.vol20 is None else s.vol20 * 100, 1)} | {s.verdict} |")
    lines += ["",
              "> 「距 20 日线」正数=在均线上方；「量比」= 当日量 / 5 日均量；"
              "「距 60 日高」恒为负，越接近 0 越强；「20 日波动」是年化值。", ""]

    lines += ["## 2. 数据检查", ""]
    failed = [c for c in brief.checks if not c.ok]
    if not brief.checks:
        lines.append("- 没有检查结果")
    elif not failed:
        lines.append(f"- ✓ 全部 {len(brief.checks)} 项检查通过")
    else:
        for check, level, where, detail in _group_checks(failed):
            mark = "✗" if level == "error" else "!"
            lines.append(f"- {mark} **{CHECK_LABELS.get(check, check)}**（{where}）：{detail}")
        lines.append("")
        lines.append(f"> 共 {len(brief.checks)} 项检查，{len(failed)} 项需要留意。")
    lines.append("")

    if brief.intraday:
        lines += [f"> 注意：{brief.intraday_at} 的日线还在盘中，本次统计截止到 "
                  f"{brief.date}（最后一个收盘日），盘中数据不参与任何指标计算。", ""]
    return "\n".join(lines)


# ------------------------------------------------------------------ HTML
def render_html(brief) -> str:
    lead_cls = LEVEL_CLASS.get(brief.level, "mute")
    blocks = "".join(
        f'<div class="card"><div class="label">{label}</div>'
        f'<div class="value {cls}">{value}</div><div class="sub">{sub}</div></div>'
        for label, value, cls, sub in [
            ("标的数", len(brief.stats), "", "指数看环境，个股看结构"),
            ("涨 / 跌", f"{brief.advancers} / {brief.decliners}",
             "bad" if brief.advancers > brief.decliners else "ok",
             f"平 {brief.flats} 个" if brief.flats else "无平盘"),
            ("中位涨跌", f"{brief.median_pct:+.2f}%", _sign_cls(brief.median_pct),
             "比均值抗极端值"),
            ("最强 / 最弱",
             f"{(brief.best.pct_chg if brief.best else 0):+.2f}% / "
             f"{(brief.worst.pct_chg if brief.worst else 0):+.2f}%", "",
             f"{html.escape((brief.best.name or brief.best.symbol) if brief.best else '', quote=True)} / "
             f"{html.escape((brief.worst.name or brief.worst.symbol) if brief.worst else '', quote=True)}"),
        ])

    rows = ""
    for s in brief.stats:
        spark = _spark(s.spark, color=C_UP if s.pct_chg > 0 else C_DOWN)
        rows += f"""<tr>
  <td class="pname">{html.escape(s.name or s.symbol, quote=True)}<div class="muted small">{html.escape(s.symbol, quote=True)}</div></td>
  <td class="num">{_num(s.close)}</td>
  <td class="num {_sign_cls(s.pct_chg)}"><b>{_pct(s.pct_chg)}</b></td>
  <td class="num {_sign_cls(None if s.ret5 is None else s.ret5 * 100)}">{_pct(None if s.ret5 is None else s.ret5 * 100)}</td>
  <td class="num {_sign_cls(None if s.ret20 is None else s.ret20 * 100)}">{_pct(None if s.ret20 is None else s.ret20 * 100)}</td>
  <td class="num {_sign_cls(None if s.dev20 is None else s.dev20 * 100)}">{_pct(None if s.dev20 is None else s.dev20 * 100)}</td>
  <td class="num">{_ratio(s.vr5)}</td>
  <td class="num muted">{_pct(None if s.dd60 is None else s.dd60 * 100)}</td>
  <td class="num muted">{_pct(None if s.vol20 is None else s.vol20 * 100, 1)}</td>
  <td class="barcell">{spark}</td>
  <td><span class="tag {_sign_cls(s.pct_chg) if s.verdict != '正常波动' else ''}"
      title="{html.escape(s.note, quote=True)}">{html.escape(s.verdict, quote=True)}</span></td>
</tr>"""

    # 按共享日期轴对齐曲线（防止不同长度/停牌导致日期错位），同名标的带代码防覆盖
    name_counts: dict[str, int] = {}
    for s in brief.stats:
        label = s.name or s.symbol
        name_counts[label] = name_counts.get(label, 0) + 1
    all_dates = sorted({d for s in brief.stats for d in getattr(s, "spark_dates", [])})
    chart_series: dict[str, list[float | None]] = {}
    for s in brief.stats:
        base_label = s.name or s.symbol
        key = f"{base_label}({s.symbol})" if name_counts.get(base_label, 0) > 1 else base_label
        s_dates = getattr(s, "spark_dates", [])
        if all_dates and len(s_dates) == len(s.spark):
            by_d = dict(zip(s_dates, s.spark))
            chart_series[key] = [by_d.get(d) for d in all_dates]
        else:
            chart_series[key] = list(s.spark)
    chart = _normalized(chart_series)

    # 检查表只列没通过的 —— 8 标的 × 6 项 = 48 行全过也列出来，看板会被淹掉
    failed = [c for c in brief.checks if not c.ok]
    if failed:
        check_rows = "".join(
            f'<tr><td class="mono">{html.escape(check)}</td>'
            f'<td class="muted">{"阻断" if level == "error" else "提醒"}</td>'
            f'<td class="{"bad" if level == "error" else "warn"}">'
            f'{"✗" if level == "error" else "!"}</td>'
            f'<td>{html.escape(where)}</td>'
            f'<td>{html.escape(detail)}</td></tr>'
            for check, level, where, detail in _group_checks(failed))
        check_block = (f'<table><thead><tr><th>检查</th><th>级别</th><th></th>'
                       f'<th>标的</th><th>说明</th></tr></thead><tbody>{check_rows}</tbody></table>'
                       f'<p class="muted small">共 {len(brief.checks)} 项检查，'
                       f'{len(failed)} 项需要留意；其余全部通过。</p>')
    else:
        check_block = (f'<p class="ok-text">✓ 全部 {len(brief.checks)} 项检查通过：'
                       f'OHLC 自洽、涨跌幅与收盘价一致、无零成交、交易日无缺口、'
                       f'末根 K 线不落后。</p>')

    banner = ""
    if brief.blocked:
        banner = ('<div class="banner">⛔ 行情数据自检未通过：'
                  + html.escape("；".join(c.detail for c in brief.errors[:2]))
                  + '</div>')
    intraday = (f'<p class="notice">{html.escape(brief.intraday_at)} 的日线还在盘中，'
                f'本次统计截止 <b>{html.escape(brief.date)}</b>（最后一个收盘日），'
                f'盘中数据不参与指标计算。</p>') if brief.intraday else ""

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>行情看板 · {html.escape(brief.date)}</title>
<style>
  *{{box-sizing:border-box}}
  body{{margin:0;background:{C_BG};color:{C_INK};
    font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
  .wrap{{max-width:1040px;margin:0 auto;padding:28px 20px 60px}}
  header.top{{display:flex;justify-content:space-between;align-items:flex-end;
    border-bottom:2px solid {C_INK};padding-bottom:10px;margin-bottom:14px}}
  h1{{font-size:24px;margin:0;letter-spacing:-0.02em}}
  h2{{font-size:15px;margin:34px 0 12px;padding-left:9px;border-left:3px solid {C_ACCENT}}}
  .muted{{color:{C_MUTED}}} .small{{font-size:11px}}
  .bad{{color:{C_UP}}} .ok{{color:{C_DOWN}}} .warn{{color:{C_WARN}}}
  .lead{{border-left:4px solid #9ca3af;background:{C_CARD};padding:18px 22px;
    border-radius:0 10px 10px 0;margin:0 0 4px}}
  .lead-head{{font-size:20px;font-weight:600;line-height:1.45;margin:0}}
  .lead-sub{{font-size:13px;color:#4b5563;margin:7px 0 0;line-height:1.55}}
  .lead-ok{{border-color:{C_DOWN};background:#ecfdf5}}
  .lead-bad{{border-color:{C_UP};background:#fef2f2}}
  .lead-warn{{border-color:{C_WARN};background:#fffbeb}}
  .lead-mute{{border-color:#9ca3af;background:{C_CARD}}}
  .cards{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:18px 0 6px}}
  .card{{border:1px solid {C_LINE};border-radius:8px;padding:12px 14px;background:{C_CARD}}}
  .card .label{{font-size:12px;color:{C_MUTED}}}
  .card .value{{font-size:22px;font-weight:600;margin:2px 0 1px;letter-spacing:-0.01em}}
  .card .sub{{font-size:11px;color:{C_MUTED}}}
  .banner{{background:#fef2f2;border:1px solid #fecaca;color:#991b1b;
    padding:10px 14px;border-radius:8px;margin:14px 0;font-size:13px}}
  .notice{{background:#fffbeb;border:1px solid #fde68a;color:#92400e;
    padding:9px 14px;border-radius:8px;font-size:12.5px;margin:12px 0}}
  table{{width:100%;border-collapse:collapse;margin:10px 0;font-size:13px}}
  th,td{{padding:7px 8px;border-bottom:1px solid {C_LINE};text-align:left}}
  th{{font-size:11px;color:{C_MUTED};font-weight:500;background:#fafafa;white-space:nowrap}}
  td.num{{text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}}
  .pname{{font-weight:600;white-space:nowrap}}
  .barcell{{width:96px;min-width:96px}}
  .spark{{display:block}}
  .tag{{display:inline-block;padding:1px 7px;border-radius:4px;font-size:11px;
    background:#eef2f7;color:#374151;border:1px solid #e2e8f0;white-space:nowrap}}
  .tag.bad{{background:#fef2f2;color:{C_UP};border-color:#fecaca}}
  .tag.ok{{background:#ecfdf5;color:{C_DOWN};border-color:#a7f3d0}}
  .chart{{margin:10px 0;border:1px solid {C_LINE};border-radius:8px;padding:10px 6px 4px}}
  .mono{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11.5px}}
  .ok-text{{color:{C_DOWN};font-size:13px}}
  footer{{margin-top:34px;border-top:1px solid {C_LINE};padding-top:12px;
    font-size:11px;color:{C_MUTED}}}
</style></head>
<body><div class="wrap">
<header class="top">
  <div><h1>行情看板</h1>
    <div class="muted small">数据截止 {html.escape(brief.date)}（收盘）　·　
      自动从公开行情接口抓取并归一化，落地原始 JSON 可回溯</div></div>
  <div class="muted small">生成于 {datetime.now():%Y-%m-%d %H:%M}</div>
</header>
<section class="lead lead-{lead_cls}">
  <p class="lead-head">{html.escape(brief.headline)}</p>
  <p class="lead-sub">{html.escape(brief.sub)}</p>
</section>
{intraday}
{banner}
<section class="cards">{blocks}</section>

<h2>近 60 日归一化走势（首日 = 100）</h2>
{chart}

<h2>分标的</h2>
<table><thead><tr><th>标的</th><th>收盘</th><th>今日</th><th>近 5 日</th><th>近 20 日</th>
<th>距 20 日线</th><th>量比</th><th>距 60 日高</th><th>20 日波动</th><th>走势</th><th>判断</th>
</tr></thead><tbody>{rows}</tbody></table>

<h2>数据检查</h2>
{check_block}

<footer>
<strong>怎么看这一页</strong>　最上面那句是结论：涨跌家数 + 中位涨跌 + 大盘方向。<br>
红=涨、绿=跌（A 股习惯）。「量比」= 当日成交量 ÷ 近 5 日均量；
「20 日波动」是年化标准差；「距 60 日高」恒为负，越接近 0 说明离前高越近。<br>
所有指标只用<b>已收盘</b>的 K 线计算；换源只影响取数，分析口径不变。
</footer>
</div></body></html>"""


# ------------------------------------------------------------------ 终端
def console_summary(brief, files: dict, width: int = 62) -> str:
    out = [f"行情简报 · {brief.date}（收盘）", "─" * width]
    out += _wrap(brief.headline, width)
    if brief.sub:
        # 按分句换行，别在「五粮液」中间断开 —— 中文折行没有词边界，只能靠标点切
        clauses = [c for c in brief.sub.split("；") if c]
        for i, clause in enumerate(clauses):
            text = clause + ("；" if i < len(clauses) - 1 else "")
            for ln in _wrap(text, width - 2):
                out.append("  " + ln)
    out.append("")

    warns = [c for c in brief.checks if not c.ok and c.level == "warn"]
    real = [c for c in warns if c.check != "bar.intraday"]      # 盘中是新常态，不占提醒位
    if brief.blocked:
        out.append(f"数据：{len(brief.errors)} 项检查没通过 —— 这版结论不能用")
    elif real:
        out.append(f"数据：检查通过，{len(real)} 条提醒（{real[0].label}）")
    elif brief.intraday:
        out.append(f"数据：检查通过（{brief.intraday_at} 盘中未收盘，未计入）")
    else:
        out.append("数据：全部检查通过")
    out.append("")

    out.append("分标的")
    out.append("  " + _pad("标的", 16) + _pad("今日", 9) + _pad("近20日", 10)
               + _pad("距20日线", 10) + _pad("量比", 7) + "判断")
    for s in brief.stats:
        out.append("  " + _pad(s.name or s.symbol, 16) + _pad(_pct(s.pct_chg), 9)
                   + _pad(_pct(None if s.ret20 is None else s.ret20 * 100), 10)
                   + _pad(_pct(None if s.dev20 is None else s.dev20 * 100), 10)
                   + _pad(_ratio(s.vr5), 7) + s.verdict)
    out.append("")

    out.append("下一步")
    out.append(f"  > 看板（双击即开）  {files.get('html', '')}")
    out.append(f"  > 完整简报          {files.get('md', '')}")
    out.append(f"  > 原始行情 JSON     {files.get('json', '')}")
    return "\n".join(out)


def _pad(text, width: int) -> str:
    """中文按 2 格宽对齐 —— 终端里 str.ljust 会算错。"""
    import unicodedata
    s = str(text)
    used = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)
    return s + " " * max(1, width - used)


_NO_LEAD = "，。、；：！？%）」』】,.;:!?)"


def _wrap(text: str, width: int) -> list[str]:
    import unicodedata
    s = str(text)
    out, start, n = [], 0, len(text)
    while start < n:
        used, end = 0, start
        while end < n:
            used += 2 if unicodedata.east_asian_width(s[end]) in "WF" else 1
            if used > width:
                break
            end += 1
        if end >= n:
            out.append(s[start:])
            break
        cut = end
        while cut < n and s[cut] in _NO_LEAD:
            cut += 1
        out.append(s[start:cut])
        start = cut
    return out or [""]
