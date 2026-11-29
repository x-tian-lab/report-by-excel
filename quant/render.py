# -*- coding: utf-8 -*-
"""渲染：Markdown 简报 + 单文件 HTML 看板（零外链、零 JS 依赖）。

HTML 里的图是手写 SVG：不引 CDN、不引图表库，双击就能看，丢进飞书/邮件也不会白屏。
"""

from __future__ import annotations

import html
import math
from datetime import datetime

from . import attrib as ATT
from . import measures as M

# 浅色主题（看板默认给人看，白底黑字最稳）
C_BG = "#ffffff"
C_INK = "#1f2937"
C_MUTED = "#6b7280"
C_LINE = "#e5e7eb"
C_ACCENT = "#2563eb"
C_BAD = "#dc2626"
C_WARN = "#d97706"
C_OK = "#059669"
C_CARD = "#f9fafb"


def _cls(verdict: str) -> str:
    if "阻断" in verdict or "恶化" in verdict:
        return "bad"
    if verdict == "改善":
        return "ok"
    if verdict == "样本不足":
        return "warn"
    return "mute"


# 看板面向业务方，判定词用白话；专业术语放在 title 里，鼠标悬停能看到
VERDICT_PLAIN = {
    "改善": "好转",
    "恶化(显著)": "明显变差",
    "恶化(不显著)": "略差",
    "持平": "正常",
    "差异不显著": "正常",
    "样本不足": "样本少",
    "结论阻断": "数据不可用",
}


def _badge(verdict: str) -> str:
    text = VERDICT_PLAIN.get(verdict, verdict)
    return (f'<span class="badge {_cls(verdict)}" title="{html.escape(verdict)}">'
            f'{html.escape(text)}</span>')


def _fmt_pct(value: float, digits: int = 2) -> str:
    return f"{value * 100:.{digits}f}%"


def _fmt_signed(value: float | None, digits: int = 2, unit: str = "pp") -> str:
    return "—" if value is None else f"{value:+.{digits}f}{unit}"


def _pp(value: float, digits: int = 1) -> str:
    """带符号的 pp 数值。round 之后 -0.0 要归一成 0.0，否则表格里会冒出「-0.0」。"""
    v = round(float(value), digits)
    if v == 0:
        v = 0.0
    return f"{v:+.{digits}f}"


def _share(value: float) -> str:
    """占总 Δ 的比例。先取整再判断，避免负零变成「-0%」。"""
    pct = round(value * 100)
    return "—" if abs(pct) < 1 else f"{pct:+d}%"


def _cell(text) -> str:
    """Markdown 表格单元格转义：竖线会把列截断，换行会把行拆散。"""
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


# ------------------------------------------------------------------ Markdown
def render_brief_md(brief, trend_rows: list[dict], project_trends: dict[str, list[dict]],
                    registry=None) -> str:
    sections: list[tuple[str, list[str]]] = []
    base_text = (f"基线 {_fmt_pct(brief.base_rate)}"
                 f"（近 {brief.window} 个有数日，{brief.baseline_days} 天）"
                 if brief.baseline_days else "基线：数据不足，尚不能对比")
    head = [
        f"# 量化简报 · {brief.date}",
        "",
        f"> 裁决：**{brief.verdict}**　|　质检量 {brief.qc_volume} 通　|　"
        f"不通过 {brief.failed} 条　|　错误率 {_fmt_pct(brief.fail_rate)} "
        f"(95% CI {_fmt_pct(brief.ci[0], 1)} ~ {_fmt_pct(brief.ci[1], 1)})　|　"
        f"{base_text}",
        "",
    ]
    if brief.blocked:
        head += [
            "> ⛔ **质量闸门未通过，本日结论不可用。** 下面所有比率都建立在可能有问题的数据上，"
            "只作排查线索，不要拿去汇报。",
            "",
        ]

    # 1 总体
    overlap = "重叠，差异不显著" if M.ci_overlap(brief.ci, brief.base_ci) else "不重叠"
    body = [
        "| 指标 | 今日 | 基线 | 差 | 说明 |",
        "|---|---|---|---|---|",
        f"| 质检量 | {brief.qc_volume} | — | — | 通过+不通过+待优化 |",
        f"| 不通过 | {brief.failed} | — | — | 分母不含待质检 |",
        f"| 错误率 | {_fmt_pct(brief.fail_rate)} | {_fmt_pct(brief.base_rate)} | "
        f"{brief.delta_pp:+.2f}pp | CI 与基线{overlap} |",
        f"| 业务类 | {brief.business_fail} | — | — | 含多标签重复计 |",
        f"| 基建类 | {brief.infra_fail} | — | — | 含多标签重复计 |",
        f"| 待优化 | {brief.optimize} | — | — | 不计入错误率 |",
        f"| 待质检 | {brief.pending} | — | — | 不计入质检量 |",
        "",
    ]
    sections.append(("总体", body))

    # 2 分项目
    body = [
        "| 项目 | 质检量 | 不通过 | 占当日不通过 | 错误率 | 95% CI | 基线 | Δ | 稳健 z | 裁决 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for p in brief.projects:
        z = "—" if p.z is None else f"{p.z:+.2f}"
        body.append(
            f"| {p.project} | {p.qc_volume} | {p.failed} | {_fmt_pct(p.contrib, 0)} | "
            f"{_fmt_pct(p.fail_rate)} | {_fmt_pct(p.ci[0], 1)}~{_fmt_pct(p.ci[1], 1)} | "
            f"{_fmt_pct(p.base_rate)} | {p.delta_pp:+.2f}pp | {z} | {p.verdict} |"
        )
    body += ["", "> 稳健 z 用中位数/MAD，样本不足 5 天不出数；点估计差额小于区间宽度时不要当结论。", ""]
    if any(p.cusum_text for p in brief.projects):
        body += ["**累积漂移（CUSUM）** —— 不看单日，看连续偏离攒够没有：", ""]
        for p in brief.projects:
            body.append(f"- {p.project}：{p.cusum_text}")
        body.append("")

    sw = [p for p in brief.projects if p.sw_rate is not None]
    if sw:
        body += [f"**错峰对比（上周同日 {brief.same_weekday}）** —— 周一和周五班次结构不同，同日比更公平：",
                 "", "| 项目 | 本周 | 上周同日 | Δ |", "|---|---|---|---|"]
        for p in sw:
            body.append(f"| {p.project} | {_fmt_pct(p.fail_rate)} | {_fmt_pct(p.sw_rate)} | "
                        f"{_fmt_signed(p.sw_delta_pp)} |")
        body += ["", f"> 单日对单日，参考用；和上面的判断不一致时，以上面的 {brief.window} 天基线为准。", ""]
    sections.append(("分项目", body))

    # 3 归因
    attrs = [(p, p.attrib) for p in brief.projects if p.attrib is not None]
    if attrs:
        body = []
        if brief.blocked:
            body += ["> ⛔ 质量闸门未通过，归因同样不可用，只作排查线索。", ""]
        if brief.attrib_headline and brief.attrib_headline != ATT.NO_ATTR:
            body += [f"**一句话**：{_cell(brief.attrib_headline)}", ""]
        elif not any(a.decomposable for _, a in attrs):
            note = ATT.no_attr_note([a for _, a in attrs])
            if note:
                body += [f"> {_cell(note)}", ""]

        split = brief.project_split or {}
        if split.get("items"):
            if split.get("verdict") == "可分解":
                body += ["**项目层** —— 每个项目对整体 Δ 的贡献（可加，合计 = 整体 Δ）：", "",
                         "| 项目 | 今日不通过 | 基线不通过 | 贡献 | 占总 Δ |",
                         "|---|---|---|---|---|"]
                for s in split["items"]:
                    body.append(
                        f"| {_cell(s.project)} | {s.today_failed} | {s.base_failed} | "
                        f"{_pp(s.contrib_pp, 2)}pp | {_share(s.share_of_delta)} |")
                body += ["",
                         f"> 合计 {_pp(split['delta_pp'] - split['residual_pp'], 2)}pp ＝ "
                         f"整体 Δ {_pp(split['delta_pp'], 2)}pp"
                         f"（残差 {_pp(split['residual_pp'], 2)}pp）。"
                         f"分母统一为当日全部质检量，所以单个项目的**贡献 ≠ 它自己的 Δ**。", ""]
            else:
                body += [f"> 项目层不下分解：整体 Δ {split['delta_pp']:+.2f}pp "
                         f"不显著或过小，拆到项目上属于过度解读。", ""]

        body += ["**原因层** —— shift-share 双重分解：贡献 = 整体效应 + 结构效应", ""]
        for p, a in attrs:
            if not a.decomposable:
                if any(x.decomposable for _, x in attrs):
                    body.append(f"- **{_cell(p.project)}**：{a.verdict} —— {_cell(a.note)}")
                    body.append("")
                continue
            body += [f"**{_cell(p.project)}** —— {a.direction} {abs(a.delta_pp):.1f}pp", "",
                     "| 原因 | 今日通话 | 贡献 | 整体效应 | 结构效应 | 占比(基线→今日) | 判断 | 样本 |",
                     "|---|---|---|---|---|---|---|---|"]
            for i in a.items[:8]:
                body.append(
                    f"| {_cell(i.reason1)} | {i.today_calls} | {_pp(i.contrib_pp)}pp | "
                    f"{_pp(i.level_pp)}pp | {_pp(i.mix_pp)}pp | {i.share_text} | "
                    f"{i.kind} | {i.confidence} |")
            body.append("")
        if any(a.decomposable for _, a in attrs):
            body += [
                "> **整体效应** = 按基线结构分摊的整体变化（环境变差，谁都躲不过）；"
                "**结构效应** = 该原因自身占比漂移带来的额外部分。",
                "> 「跟随整体」说明它只是被拖累，**别在这个原因上找根因**；"
                "「结构性问题」才是该动手的地方；「新出现」优先查变更。",
                "> 分解项之间不独立，不要单独引用某一项的不确定性（所以这里不给单项区间）。",
                "",
            ]
        sections.append(("归因：Δ 拆到原因上", body))

    # 3 原因结构
    if any(p.reasons for p in brief.projects):
        body = []
        for p in brief.projects:
            if not p.reasons:
                continue
            body += [f"**{p.project}**", "",
                     "| 分类 | 一级原因 | 涉及通话 | 占当日不通过 | 基线占比 | Δ | 判断 |",
                     "|---|---|---|---|---|---|---|"]
            for s in p.reasons[:8]:
                body.append(
                    f"| {_cell(s.category)} | {_cell(s.reason1)} | {s.calls} | "
                    f"{_fmt_pct(s.share, 1)} | {_fmt_pct(s.base_share, 1)} | "
                    f"{s.delta_pp:+.1f}pp | {s.verdict} |"
                )
            body.append("")
        sections.append(("原因结构", body))

    # 4 派生指标
    if registry:
        body: list[str] = []
        for p in brief.projects:
            cells = [(m.label, p.derived.get(m.id), m.format, m.note) for m in registry]
            if not any(v is not None for _, v, _, _ in cells):
                continue
            body += [f"**{p.project}**", "", "| 指标 | 值 | 口径 |", "|---|---|---|"]
            for label, value, fmt, note in cells:
                body.append(f"| {_cell(label)} | {fmt(value) if value is not None else '—'} | {_cell(note)} |")
            body.append("")
        if body:
            body += ["> 这几项来自 `quant/metrics.yaml`，改配置即可增删，不用改代码。", ""]
            sections.append(("派生指标", body))

    # 4 语言 / 版本
    fam = [(p, f) for p in brief.projects for f in p.families]
    if fam:
        body = ["| 项目 | 语言 | 版本 | 质检量 | 不通过 | 错误率 | 95% CI |", "|---|---|---|---|---|---|---|"]
        for p, f in fam:
            lo, hi = M.wilson(f["failed"], f["qc_volume"])
            body.append(
                f"| {p.project} | {f['language']} | {f['version']} | {f['qc_volume']} | "
                f"{f['failed']} | {_fmt_pct(M.rate(f['failed'], f['qc_volume']))} | "
                f"{_fmt_pct(lo, 1)}~{_fmt_pct(hi, 1)} |"
            )
        body.append("")
        sections.append(("语言 / 版本维度（上游日报没有这一层）", body))

    # 5 趋势
    if trend_rows:
        body = ["| 日期 | 质检量 | 不通过 | 错误率 | 95% CI | 环比 |", "|---|---|---|---|---|---|"]
        for r in trend_rows:
            wow = "—" if r["wow_pp"] is None else f"{r['wow_pp']:+.2f}pp"
            body.append(
                f"| {r['date']} | {r['qc_volume']} | {r['failed']} | {_fmt_pct(r['fail_rate'])} | "
                f"{_fmt_pct(r['ci'][0], 1)}~{_fmt_pct(r['ci'][1], 1)} | {wow} |"
            )
        body.append("")
        sections.append((f"近 {len(trend_rows)} 天（全部项目合计）", body))

    # 6 质量闸门
    body = ["| 检查 | 级别 | 结果 | 说明 |", "|---|---|---|---|"]
    for c in brief.checks:
        mark = "✓" if c.passed else ("✗" if c.severity == "error" else "!")
        body.append(f"| `{c.name}` | {c.severity} | {mark} | {_cell(c.message or '—')} |")
    body.append("")
    for c in brief.checks:
        if not c.passed and c.details:
            body.append(f"- `{c.name}`：{'；'.join(str(d) for d in c.details[:6])}")
    body.append("")
    sections.append(("质量闸门", body))

    # 7 数据质量
    body = [f"- {note}" for note in brief.notes] or ["- 无异常"]
    if brief.recon_bad:
        body += ["", "| 项目 | 指标 | 日报 | 重算 |", "|---|---|---|---|"]
        for row in brief.recon_bad[:12]:
            body.append(f"| {_cell(row['project'])} | {_cell(row['metric'])} | "
                        f"{row['expect']} | {row['actual']} |")
    body.append("")
    sections.append(("数据质量", body))

    # 8 覆盖与口径
    cov = brief.coverage
    body = [
        f"- 报告日（含）前共 {cov.get('total_days', 0)} 个有数日；"
        f"最近 14 天中有数：{', '.join(cov.get('recent_days', []))}",
        f"- 上周同日：{brief.same_weekday or '数据不足'}",
        "- 质检量 = 通过 + 不通过 + 待优化；待质检单列不计入",
        "- 业务/基建计数按分类多标签各自计入，因此相加可能大于不通过条数",
        "- 同一通话多行消息按（通话ID + 任务说明）折叠",
        f"- 生成时间：{datetime.now():%Y-%m-%d %H:%M}（quant layer）",
        "",
    ]
    sections.append(("覆盖与口径", body))

    out = list(head)
    for index, (title, lines) in enumerate(sections, start=1):
        out.append(f"## {index}. {title}")
        out.append("")
        out.extend(lines)
    return "\n".join(out)


# ------------------------------------------------------------------ SVG
def _line_chart(rows: list[dict], title: str, width: int = 660, height: int = 200,
                ref: tuple[float, str] | None = None) -> str:
    """错误率折线 + 95% CI 带。纵轴从 0 起，避免视觉夸大。

    ``ref`` 给一条虚线参考线（通常是「近 N 天平均」），让人一眼看出「比平时高多少」——
    这是业务方看图时第一个要回答的问题，不该让他自己去对照刻度。
    """
    if not rows:
        return '<p class="muted">暂无序列</p>'
    pad_l, pad_r, pad_t, pad_b = 46, 12, 16, 28
    inner_w = width - pad_l - pad_r
    inner_h = height - pad_t - pad_b
    # 上限对齐到 5% 的整数档，否则刻度会变成 58%/44%/29% 这种读不出意义的数字
    raw_hi = max([r["ci"][1] for r in rows] + [0.05]) * 1.15
    hi = math.ceil(raw_hi * 20) / 20
    n = len(rows)
    step = inner_w / max(n - 1, 1)

    def x(i: int) -> float:
        return pad_l + i * step

    def y(v: float) -> float:
        return pad_t + inner_h - (v / hi) * inner_h

    upper = " ".join(f"{x(i):.1f},{y(r['ci'][1]):.1f}" for i, r in enumerate(rows))
    lower = " ".join(f"{x(i):.1f},{y(rows[i]['ci'][0]):.1f}" for i in range(n - 1, -1, -1))
    band = f"{upper} {lower}"
    points = " ".join(f"{x(i):.1f},{y(r['fail_rate']):.1f}" for i, r in enumerate(rows))

    grid = []
    for k in range(5):
        v = hi * k / 4
        gy = y(v)
        grid.append(f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{width - pad_r}" y2="{gy:.1f}" stroke="{C_LINE}"/>')
        grid.append(f'<text x="{pad_l - 6}" y="{gy + 3.5:.1f}" text-anchor="end" '
                    f'font-size="10" fill="{C_MUTED}">{v * 100:.0f}%</text>')

    dots = "".join(
        f'<circle cx="{x(i):.1f}" cy="{y(r["fail_rate"]):.1f}" r="3" fill="{C_BAD}">'
        f'<title>{html.escape(str(r["date"]), quote=True)} 错误率 {_fmt_pct(r["fail_rate"])}'
        f'（CI {_fmt_pct(r["ci"][0], 1)}~{_fmt_pct(r["ci"][1], 1)}，不通过 {r["failed"]}/{r["qc_volume"]}）</title></circle>'
        for i, r in enumerate(rows)
    )
    labels = "".join(
        f'<text x="{x(i):.1f}" y="{height - 8}" text-anchor="middle" font-size="9" '
        f'fill="{C_MUTED}">{html.escape(str(r["date"])[5:], quote=True)}</text>'
        for i, r in enumerate(rows)
        if i % max(1, n // 7) == 0 or i == n - 1
    )
    if ref is not None:
        ry = y(ref[0])
        if 0 <= ry <= height:      # 参考线落到画面外就不画，免得误导
            grid.append(f'<line x1="{pad_l}" y1="{ry:.1f}" x2="{width - pad_r}" y2="{ry:.1f}" '
                        f'stroke="{C_MUTED}" stroke-width="1" stroke-dasharray="4 3" opacity="0.75"/>')
    # 参考线的名字写进图注，不写在图上 —— 小图里任何贴边标签都会压到折线
    ref_note = f"　虚线 = {html.escape(ref[1])}" if ref is not None else ""
    return f"""<figure class="chart">
<figcaption>{html.escape(title)}<span class="muted">　阴影为 95% 区间（早期样本少，区间天然宽）{ref_note}</span></figcaption>
<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img">
  <rect x="0" y="0" width="{width}" height="{height}" fill="{C_BG}"/>
  {''.join(grid)}
  <polygon points="{band}" fill="{C_ACCENT}" opacity="0.10" stroke="none"/>
  <polyline points="{points}" fill="none" stroke="{C_BAD}" stroke-width="2.2" stroke-linejoin="round"/>
  {dots}
  {labels}
</svg>
</figure>"""


def _bar(value: float, max_value: float, color: str = C_ACCENT) -> str:
    width = 0 if max_value <= 0 else min(100, value / max_value * 100)
    return (f'<span class="bar"><span class="fill" style="width:{width:.1f}%;'
            f'background:{color}"></span></span>')


# ------------------------------------------------------------------ HTML
def render_dashboard_html(briefs: dict, trend_all: list[dict],
                          project_trends: dict[str, list[dict]], db_meta: dict,
                          registry=None) -> str:
    """briefs: {date: DailyBrief}；trend_all: 合计序列。"""
    latest = max(briefs) if briefs else ""
    brief = briefs[latest] if latest else None

    banner = ""
    if brief and brief.blocked:
        detail = "；".join(brief.qa.get("failed_errors") or [])
        banner = f'<div class="banner">质量检查未通过：{html.escape(detail)}</div>'

    plain = (brief.plain if brief else None) or {}
    if plain.get("head"):
        lead = (f'<section class="lead lead-{plain.get("level", "mute")}">'
                f'<p class="lead-head">{html.escape(plain["head"])}</p>'
                f'<p class="lead-sub">{html.escape(plain.get("sub", ""))}</p></section>')
    else:
        lead = ""

    toc = ('<nav class="toc">'
           '<a href="#overview">总览</a>'
           '<a href="#trend">趋势</a>'
           '<a href="#projects">分项目</a>'
           '<a href="#attrib">归因</a>'
           '<a href="#reasons">原因结构</a>'
           '<a href="#metrics">派生指标</a>'
           '<a href="#gate">质量闸门</a>'
           '</nav>')

    cards = ""
    if brief:
        cards = f"""
<section class="cards" id="overview">
  <div class="card"><div class="label">质检量</div><div class="value">{brief.qc_volume}</div>
    <div class="sub">通 · 通过 {brief.passed} / 不通过 {brief.failed} / 待优化 {brief.optimize}</div></div>
  <div class="card"><div class="label">错误率</div><div class="value {_cls(brief.verdict)}">{_fmt_pct(brief.fail_rate)}</div>
    <div class="sub">{brief.failed} / {brief.qc_volume} 通 · 95% 区间 {_fmt_pct(brief.ci[0], 1)}~{_fmt_pct(brief.ci[1], 1)}</div></div>
  <div class="card"><div class="label">近 {brief.window} 天平均</div><div class="value">{_fmt_pct(brief.base_rate)}</div>
    <div class="sub">今天比它 {brief.delta_pp:+.2f}pp · {_badge(brief.verdict)}</div></div>
  <div class="card"><div class="label">待质检</div><div class="value">{brief.pending}</div>
    <div class="sub">条 · 还没人看，不计入错误率</div></div>
</section>"""

    rows_html = ""
    if brief:
        max_rate = max([p.fail_rate for p in brief.projects] + [0.001])
        for p in brief.projects:
            notes = [p.z_verdict] if p.z is not None else ["样本少"]
            if p.cusum.get("triggered"):
                notes.append(f"CUSUM {p.cusum.get('score', 0)}σ")
            zval = "—" if p.z is None else f"{p.z:+.2f}"
            rows_html += f"""<tr>
  <td class="pname">{html.escape(p.project)}</td>
  <td class="num">{p.qc_volume}</td>
  <td class="num">{p.failed}</td>
  <td class="num muted">{_fmt_pct(p.contrib, 0)}</td>
  <td class="num"><b>{_fmt_pct(p.fail_rate)}</b><div class="muted small">CI {_fmt_pct(p.ci[0], 1)}~{_fmt_pct(p.ci[1], 1)}</div></td>
  <td class="num">{_fmt_pct(p.base_rate)}</td>
  <td class="num {'bad' if p.delta_pp > 0 else 'ok'}">{_pp(p.delta_pp, 2)}pp</td>
  <td class="barcell">{_bar(p.fail_rate, max_rate, C_BAD if p.fail_rate > p.base_rate else C_OK)}</td>
  <td class="num">{zval}<div class="muted small">{' · '.join(notes)}</div></td>
  <td>{_badge(p.verdict)}</td>
</tr>"""

    reason_html = ""
    if brief:
        for p in brief.projects:
            if not p.reasons:
                continue
            reason_html += f'<tr class="group"><td colspan="6">{html.escape(p.project)}</td></tr>'
            top = max([s.share for s in p.reasons] + [0.001])
            for s in p.reasons[:6]:
                reason_html += f"""<tr>
  <td class="muted">{html.escape(s.category)}</td>
  <td>{html.escape(s.reason1)}</td>
  <td class="num">{s.calls}</td>
  <td class="num">{_fmt_pct(s.share, 1)}</td>
  <td class="barcell">{_bar(s.share, top, C_WARN)}</td>
  <td class="num {'bad' if s.delta_pp > 0 else 'ok'}">{s.delta_pp:+.1f}pp</td>
</tr>"""

    attrib_html = ""
    if brief:
        parts: list[str] = []
        if brief.blocked:
            parts.append('<div class="banner">⛔ 质量闸门未通过，归因不可用，只作排查线索。</div>')
        attrs = [p.attrib for p in brief.projects if p.attrib is not None]
        decomposable = [a for a in attrs if a.decomposable]
        head = brief.attrib_headline
        if head and head != ATT.NO_ATTR:
            parts.append(f'<p class="attr-head">{html.escape(head)}</p>')
        elif not decomposable:
            # 没东西可拆时要主动交代原因，否则读者以为这里坏了
            note = ATT.no_attr_note(attrs)
            if note:
                parts.append(f'<p class="muted">{html.escape(note)}</p>')
        split = brief.project_split or {}
        if split.get("items") and split.get("verdict") == "可分解":
            srows = "".join(
                f'<tr><td class="pname">{html.escape(s.project)}</td>'
                f'<td class="num">{s.today_failed}</td>'
                f'<td class="num">{s.base_failed}</td>'
                f'<td class="num {"bad" if s.contrib_pp > 0 else "ok"}">{_pp(s.contrib_pp, 2)}pp</td>'
                f'<td class="num muted">{_share(s.share_of_delta)}</td></tr>'
                for s in split["items"])
            parts.append(
                f'<h3 class="muted">项目层 · 合计 {_pp(split["delta_pp"] - split["residual_pp"], 2)}pp'
                f'（整体 Δ {_pp(split["delta_pp"], 2)}pp，残差 {_pp(split["residual_pp"], 2)}pp）</h3>'
                f'<table class="tight"><thead><tr><th>项目</th><th>今日不通过</th><th>基线不通过</th>'
                f'<th>贡献</th><th>占总 Δ</th></tr></thead><tbody>{srows}</tbody></table>'
                f'<p class="muted small">分母统一为当日全部质检量，'
                f'单个项目的贡献 ≠ 它自己的 Δ。</p>')
        for p in brief.projects:
            a = p.attrib
            if a is None:
                continue
            if not a.decomposable:
                # 全都拆不了时，上面已经用一句话统一交代过，不必逐个项目重复
                if decomposable:
                    parts.append(f'<p class="muted small">{html.escape(p.project)}：'
                                 f'<b>{html.escape(a.verdict)}</b> —— {html.escape(a.note)}</p>')
                continue
            arows = ""
            for i in a.items[:8]:
                arows += (f'<tr><td>{html.escape(i.reason1)}</td>'
                          f'<td class="num">{i.today_calls}</td>'
                          f'<td class="num {"bad" if i.contrib_pp > 0 else "ok"}">{_pp(i.contrib_pp)}pp</td>'
                          f'<td class="num muted">{_pp(i.level_pp)}</td>'
                          f'<td class="num muted">{_pp(i.mix_pp)}</td>'
                          f'<td class="num muted">{html.escape(i.share_text)}</td>'
                          f'<td><span class="tag">{html.escape(i.kind)}</span></td>'
                          f'<td class="muted small">{html.escape(i.confidence)}</td></tr>')
            parts.append(
                f'<h3 class="muted">{html.escape(p.project)} · {a.direction} '
                f'{abs(a.delta_pp):.1f}pp</h3>'
                f'<table><thead><tr><th>原因</th><th>今日通话</th><th>贡献</th><th>整体效应</th>'
                f'<th>结构效应</th>'
                f'<th>占比<br><span class="muted small">基线→今日</span></th>'
                f'<th>判断</th><th>样本</th></tr></thead>'
                f'<tbody>{arows}</tbody></table>')
        if parts:
            # 没有可拆项时别解释「整体效应/结构效应」—— 页面上根本没有这两列
            if decomposable:
                parts.append('<p class="muted small">整体效应 = 按基线结构分摊的整体变化；'
                             '结构效应 = 该原因自身占比漂移带来的额外部分。'
                             '「跟随整体」说明它只是被拖累，别在这个原因上找根因。</p>')
            attrib_html = "".join(parts)

    sw_html = ""
    if brief and any(p.sw_rate is not None for p in brief.projects):
        rows = "".join(
            f'<tr><td class="pname">{html.escape(p.project)}</td>'
            f'<td class="num">{_fmt_pct(p.fail_rate)}</td>'
            f'<td class="num">{_fmt_pct(p.sw_rate)}</td>'
            f'<td class="num {"bad" if (p.sw_delta_pp or 0) > 0 else "ok"}">'
            f'{_fmt_signed(p.sw_delta_pp)}</td></tr>'
            for p in brief.projects if p.sw_rate is not None)
        sw_html = (f'<h3 class="muted">错峰对比 · 上周同日 {brief.same_weekday}'
                   f'（周一和周五班次结构不同，同日比更公平）</h3>'
                   f'<table><thead><tr><th>项目</th><th>本周</th><th>上周同日</th><th>Δ</th>'
                   f'</tr></thead><tbody>{rows}</tbody></table>'
                   f'<p class="muted small">这是单日对单日，参考用；和上面的判断不一致时，'
                   f'以上面的 {brief.window} 天基线为准（单日样本小，更容易被偶然事件带偏）。</p>')

    derived_html = ""
    if brief and registry:
        for p in brief.projects:
            derived_html += f'<tr class="group"><td colspan="3">{html.escape(p.project)}</td></tr>'
            for m in registry:
                value = p.derived.get(m.id)
                derived_html += (f'<tr><td>{html.escape(m.label)}</td>'
                                 f'<td class="num">{m.format(value)}</td>'
                                 f'<td class="muted small">{html.escape(m.note)}</td></tr>')
    if not derived_html:
        derived_html = '<tr><td colspan="3" class="muted">未配置 quant/metrics.yaml</td></tr>'

    fam_html = ""
    if brief:
        for p in brief.projects:
            for f in p.families:
                lo, hi = M.wilson(f["failed"], f["qc_volume"])
                fam_html += f"""<tr>
  <td class="pname">{html.escape(p.project)}</td>
  <td>{html.escape(f['language'])}</td>
  <td>{html.escape(f['version'])}</td>
  <td class="num">{f['qc_volume']}</td>
  <td class="num">{f['failed']}</td>
  <td class="num">{_fmt_pct(M.rate(f['failed'], f['qc_volume']))}</td>
  <td class="num muted">{_fmt_pct(lo, 1)}~{_fmt_pct(hi, 1)}</td>
</tr>"""

    # 参考线：把「平时是多少」直接画在图上，省得读者自己比刻度
    base_by_proj = ({p.project: p.base_rate for p in brief.projects if p.base_volume}
                    if brief else {})
    trend_ref = None
    if brief and brief.baseline_days:
        trend_ref = (brief.base_rate,
                     f"近 {brief.window} 天平均 {brief.base_rate * 100:.2f}%")
    trend_chart = _line_chart(trend_all, "全部项目 · 错误率趋势", ref=trend_ref)

    proj_charts = "".join(
        _line_chart(rows, f"{name} · 错误率趋势",
                    ref=(base_by_proj[name],
                         f"近 {brief.window} 天平均 {base_by_proj[name] * 100:.2f}%")
                    if name in base_by_proj else None)
        for name, rows in project_trends.items() if rows
    )

    gate_html = ""
    if brief:
        for c in brief.checks:
            mark = "✓" if c.passed else ("✗" if c.severity == "error" else "!")
            klass = "ok" if c.passed else ("bad" if c.severity == "error" else "warn")
            gate_html += (f'<tr><td class="mono">{html.escape(c.name)}</td>'
                          f'<td class="muted">{c.severity}</td>'
                          f'<td class="{klass}">{mark}</td>'
                          f'<td>{html.escape(c.message or "—")}</td></tr>')

    recon_rows = ""
    if brief and brief.recon_bad:
        for row in brief.recon_bad:
            recon_rows += (f"<tr><td>{html.escape(row['project'])}</td>"
                           f"<td>{html.escape(row['metric'])}</td>"
                           f"<td class='num'>{row['expect']}</td>"
                           f"<td class='num'>{row['actual']}</td></tr>")
        recon_block = (f"<table><thead><tr><th>项目</th><th>指标</th><th>日报</th><th>重算</th>"
                       f"</tr></thead><tbody>{recon_rows}</tbody></table>")
    else:
        recon_block = '<p class="ok-text">与上游日报逐项对账全部一致。</p>'

    notes = "".join(f"<li>{html.escape(n)}</li>" for n in (brief.notes if brief else [])) or "<li>无异常</li>"

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>量化看板 · {html.escape(latest)}</title>
<style>
  *{{box-sizing:border-box}}
  body{{margin:0;background:{C_BG};color:{C_INK};
    font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
  .wrap{{max-width:1000px;margin:0 auto;padding:28px 20px 60px}}
  header.top{{display:flex;justify-content:space-between;align-items:flex-end;
    border-bottom:2px solid {C_INK};padding-bottom:10px;margin-bottom:14px}}
  h1{{font-size:24px;margin:0;letter-spacing:-0.02em}}
  h2{{font-size:15px;margin:38px 0 12px;padding-left:9px;border-left:3px solid {C_ACCENT}}}
  h3{{font-size:12px;font-weight:500;margin:16px 0 6px}}
  .muted{{color:{C_MUTED}}} .small{{font-size:11px}}
  .lead{{border-left:4px solid #9ca3af;background:#f9fafb;padding:18px 22px;
    border-radius:0 10px 10px 0;margin:0 0 4px}}
  .lead-head{{font-size:20px;font-weight:600;line-height:1.45;margin:0}}
  .lead-sub{{font-size:13px;color:#4b5563;margin:7px 0 0;line-height:1.55}}
  .lead-ok{{border-color:{C_OK};background:#ecfdf5}}
  .lead-bad{{border-color:{C_BAD};background:#fef2f2}}
  .lead-warn{{border-color:{C_WARN};background:#fffbeb}}
  .lead-mute{{border-color:#9ca3af;background:#f9fafb}}
  .toc{{display:flex;gap:3px;flex-wrap:wrap;align-items:center;
    border-bottom:1px solid {C_LINE};padding:12px 0 11px;margin:20px 0 10px;
    position:sticky;top:0;background:{C_BG};z-index:9}}
  .toc a{{font-size:13px;color:#4b5563;text-decoration:none;
    padding:5px 12px;border-radius:999px;white-space:nowrap}}
  .toc a:hover{{background:#f3f4f6;color:{C_INK}}}
  .mono{{font-family:ui-monospace,Consolas,monospace;font-size:12px}}
  .banner{{background:#fef2f2;border:1px solid {C_BAD};color:{C_BAD};border-radius:8px;
    padding:10px 14px;font-size:13px;margin-bottom:14px}}
  .cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:14px}}
  .card{{background:{C_CARD};border:1px solid {C_LINE};border-radius:8px;padding:14px}}
  .card .label{{font-size:12px;color:{C_MUTED}}}
  .card .value{{font-size:26px;font-weight:600;line-height:1.2;margin:4px 0}}
  .card .sub{{font-size:11px;color:{C_MUTED}}}
  table{{width:100%;border-collapse:collapse;font-size:13px;margin:8px 0 4px}}
  table.tight{{width:auto;min-width:560px}}
  th,td{{padding:8px 9px;border-bottom:1px solid {C_LINE};text-align:left;vertical-align:middle}}
  th{{font-size:11px;color:{C_MUTED};font-weight:500;background:{C_CARD};white-space:nowrap}}
  td.num{{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}}
  td.pname{{font-weight:600;white-space:nowrap}}
  td.barcell{{width:96px;min-width:96px}}
  tr.group td{{background:#f3f4f6;font-weight:600;font-size:12px}}
  .bad{{color:{C_BAD}}} .ok{{color:{C_OK}}} .warn{{color:{C_WARN}}} .mute{{color:{C_MUTED}}}
  .badge{{display:inline-block;padding:1px 8px;border-radius:10px;font-size:11px;
    border:1px solid currentColor}}
  .badge.bad{{background:#fef2f2}} .badge.ok{{background:#ecfdf5}}
  .badge.warn{{background:#fffbeb}} .badge.mute{{background:#f3f4f6}}
  .bar{{display:block;width:100%;height:8px;background:{C_LINE};border-radius:4px;overflow:hidden}}
  .bar .fill{{display:block;height:100%;border-radius:4px}}
  .chart{{margin:14px 0 4px;border:1px solid {C_LINE};border-radius:8px;padding:10px 12px 4px}}
  .chart figcaption{{font-size:12px;font-weight:600;margin-bottom:6px}}
  .ok-text{{color:{C_OK};font-size:13px}}
  .attr-head{{background:#f0f9ff;border-left:3px solid {C_ACCENT};padding:8px 12px;
    font-size:13px;border-radius:0 6px 6px 0;margin:6px 0 10px}}
  .tag{{display:inline-block;padding:1px 7px;border-radius:4px;font-size:11px;
    background:#eef2f7;color:#374151;border:1px solid #e2e8f0;white-space:nowrap}}
  ul.notes{{padding-left:18px;font-size:13px}}
  footer{{margin-top:36px;border-top:1px solid {C_LINE};padding-top:12px;
    font-size:11px;color:{C_MUTED}}}
</style></head>
<body><div class="wrap">
<header class="top">
  <div><h1>质检日报看板</h1>
    <div class="muted small">数据日期 {html.escape(latest)}　·　库内 {db_meta.get('days', 0)} 天 / {db_meta.get('projects', 0)} 个项目　·　数字与上游日报逐项对账</div></div>
  <div class="muted small">生成于 {datetime.now():%Y-%m-%d %H:%M}</div>
</header>
{lead}
{toc}
{banner}
{cards}
<h2 id="trend">近 14 天错误率（全部项目合计）</h2>
{trend_chart}
<h2 id="projects">分项目</h2>
<table><thead><tr><th>项目</th><th>质检量</th><th>不通过</th><th>占不通过</th><th>错误率</th><th>近 {brief.window} 天</th>
<th>差</th><th></th><th>稳健 z</th><th>判断</th></tr></thead><tbody>{rows_html}</tbody></table>
{sw_html}
<h2 id="attrib">归因：差在哪几个原因上</h2>
{attrib_html}
<h2 id="reasons">原因结构</h2>
<table><thead><tr><th>分类</th><th>一级原因</th><th>涉及通话</th><th>占当日不通过</th><th></th>
<th>较基线</th></tr></thead><tbody>{reason_html}</tbody></table>
<h2 id="metrics">派生指标</h2>
<table><thead><tr><th>指标</th><th>值</th><th>口径</th></tr></thead><tbody>{derived_html}</tbody></table>
<h2 id="family">语言 / 版本维度</h2>
<table><thead><tr><th>项目</th><th>语言</th><th>版本</th><th>质检量</th><th>不通过</th>
<th>错误率</th><th>95% CI</th></tr></thead><tbody>{fam_html}</tbody></table>
<h2 id="projtrend">分项目趋势</h2>
{proj_charts}
<h2 id="gate">质量闸门</h2>
<table><thead><tr><th>检查</th><th>级别</th><th></th><th>说明</th></tr></thead><tbody>{gate_html}</tbody></table>
<h2 id="quality">数据质量</h2>
<ul class="notes">{notes}</ul>
<h3 class="muted">与日报对账</h3>
{recon_block}
<footer>
<strong>怎么看这一页</strong>　最上面那句话是结论，下面都是证据。判断只有四种：
好转 / 变差 / 正常（差异在统计误差内）/ 样本少（不够下结论）。<br>
「pp」= 百分点，<b>27.73pp</b> 就是高出 <b>27.73 个百分点</b>。
「错误率」= 不通过 ÷ 质检量；质检量 = 通过 + 不通过 + 待优化，还没人看的「待质检」不算。
一条通话可以同时挂业务和基建标签，所以两类的数加起来会大于不通过条数。<br>
本页数字由原始导出重算，并与「每日 case 总结」逐项对账；对不上时顶部会标红。
</footer>
</div></body></html>"""
