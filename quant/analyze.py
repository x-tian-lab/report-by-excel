# -*- coding: utf-8 -*-
"""分析：把事实表变成「能下结论 / 不能下结论」的判断。

每个项目每天都会得到四个判断，这是中间层对分析的全部承诺：

1. **今天到底差没差** —— 与近 N 天合并基线的 Wilson 区间是否重叠；
2. **差得有多离谱** —— 稳健 z（中位数/MAD），样本不足就明确说「样本不足」；
3. **差在哪个原因上** —— 原因占比相对基线的漂移，按贡献排序；
4. **是谁贡献的** —— 项目对当日不通过总量的贡献度，用于定位而不是平均化。

所有判断都带 ``verdict`` 字段，取值只有：
``改善`` / ``恶化(显著)`` / ``恶化(不显著)`` / ``持平`` / ``样本不足``。
不产出「看起来还行」这种没人能用的结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import calendar as cal
from . import changepoint
from . import attrib as attrib_mod
from . import measures as M
from . import metrics as metrics_mod
from . import quality
from . import store

MIN_SAMPLE = 20       # 质检量少于这个数，比率一律标「样本不足」
MIN_POINTS = 5        # 少于这么多天，不做稳健 z


@dataclass
class ReasonStat:
    category: str
    reason1: str
    calls: int
    share: float          # 占当日不通过的比例
    base_share: float     # 占基线不通过的比例
    delta_pp: float       # 百分点差
    verdict: str


@dataclass
class ProjectBrief:
    project: str
    side: str
    scene: str
    qc_volume: int = 0
    passed: int = 0
    failed: int = 0
    optimize: int = 0
    pending: int = 0
    business_fail: int = 0
    infra_fail: int = 0
    reason_marks: int = 0
    fail_rate: float = 0.0
    ci: tuple[float, float] = (0.0, 0.0)
    base_volume: int = 0
    base_failed: int = 0
    base_rate: float = 0.0
    base_ci: tuple[float, float] = (0.0, 0.0)
    delta_pp: float = 0.0
    effect: str = "可忽略"
    z: float | None = None
    z_verdict: str = "样本不足"
    verdict: str = "样本不足"
    contrib: float = 0.0        # 占当日全部不通过的比例（归因用）
    derived: dict = field(default_factory=dict)     # 注册表算出来的派生指标
    cusum: dict = field(default_factory=dict)       # CUSUM 变点
    cusum_text: str = ""
    sw_date: str = ""           # 上周同日
    sw_rate: float | None = None
    sw_delta_pp: float | None = None
    reasons: list[ReasonStat] = field(default_factory=list)
    drift: list[ReasonStat] = field(default_factory=list)
    families: list[dict] = field(default_factory=list)
    attrib: object = None       # attrib.Attribution：Δ 拆到原因上（不显著时为空壳）

    @property
    def pending_ratio(self) -> float:
        return M.rate(self.pending, self.qc_volume + self.pending)


@dataclass
class DailyBrief:
    date: str
    window: int
    qc_volume: int = 0
    passed: int = 0
    failed: int = 0
    optimize: int = 0
    pending: int = 0
    business_fail: int = 0
    infra_fail: int = 0
    fail_rate: float = 0.0
    ci: tuple[float, float] = (0.0, 0.0)
    base_rate: float = 0.0
    base_ci: tuple[float, float] = (0.0, 0.0)
    delta_pp: float = 0.0
    verdict: str = "样本不足"
    baseline_days: int = 0
    projects: list[ProjectBrief] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    recon_bad: list[dict] = field(default_factory=list)
    coverage: dict = field(default_factory=dict)
    checks: list = field(default_factory=list)      # 质量闸门
    blocked: bool = False                           # 有 error 级检查未通过
    qa: dict = field(default_factory=dict)
    calendar_gaps: list[dict] = field(default_factory=list)
    same_weekday: str = ""
    project_split: dict = field(default_factory=dict)   # 项目层 Δ 分解
    attrib_headline: str = ""                           # 归因一句话结论
    plain: dict = field(default_factory=dict)           # 给人看的一句话结论（见 plain_verdict）


def _verdict(fails: int, volume: int, base_failed: int, base_volume: int) -> tuple[str, tuple, tuple, float, str]:
    """核心裁决：区间重叠 = 不显著；显著时再看方向。"""
    ci = M.wilson(fails, volume)
    base_ci = M.wilson(base_failed, base_volume)
    today = M.rate(fails, volume)
    base = M.rate(base_failed, base_volume)
    if volume < MIN_SAMPLE or base_volume < MIN_SAMPLE:
        return "样本不足", ci, base_ci, today - base, "可忽略"
    h = M.cohens_h(today, base)
    effect = M.effect_label(h)
    if M.ci_overlap(ci, base_ci):
        return ("持平" if abs(today - base) < 0.02 else "差异不显著"), ci, base_ci, today - base, effect
    if today < base:
        return "改善", ci, base_ci, today - base, effect
    return "恶化(显著)", ci, base_ci, today - base, effect


def _baseline_rows(conn, project: str, date: str, window: int) -> list:
    """近 window 个有数日原始行（不含当天），供计数和原因基线共用。"""
    return conn.execute(
        """SELECT date, qc_volume, failed FROM fact_day_project
           WHERE project=? AND date<? ORDER BY date DESC LIMIT ?""",
        (project, date, window),
    ).fetchall()


def _baseline(conn, project: str, date: str, window: int) -> tuple[int, int, int]:
    """近 window 天合并基线（不含当天）。返回 (质检量, 不通过, 天数)。"""
    rows = _baseline_rows(conn, project, date, window)
    return (sum(r["qc_volume"] for r in rows), sum(r["failed"] for r in rows), len(rows))


def _global_baseline(conn, date: str, window: int) -> tuple[int, int, int]:
    """统一全局日期窗口的近 window 天基线（不含当天，含当日无数据但在基线期有数据的项目）。"""
    day_rows = conn.execute(
        """SELECT DISTINCT date FROM fact_day_project
           WHERE date<? ORDER BY date DESC LIMIT ?""",
        (date, window),
    ).fetchall()
    days = [r["date"] for r in day_rows]
    if not days:
        return (0, 0, 0)
    q = ",".join("?" * len(days))
    row = conn.execute(
        f"SELECT SUM(qc_volume) v, SUM(failed) f FROM fact_day_project WHERE date IN ({q})",
        days,
    ).fetchone()
    return (int(row["v"] or 0), int(row["f"] or 0), len(days))


def _baseline_reasons(conn, project: str, date: str, window: int,
                      days: list[str] | None = None) -> tuple[dict, int]:
    if days is None:
        rows = _baseline_rows(conn, project, date, window)
        days = [r["date"] for r in rows]
    if not days:
        return {}, 0
    marks: dict[tuple[str, str], int] = {}
    q = ",".join("?" * len(days))
    for r in conn.execute(
        f"""SELECT category, reason1, SUM(marks) marks FROM fact_reason
            WHERE project=? AND date IN ({q}) GROUP BY category, reason1""",
        [project, *days],
    ):
        marks[(r["category"], r["reason1"])] = r["marks"]
    return marks, len(days)


def _history_rates(conn, project: str, date: str, limit: int = 60) -> list[float]:
    rows = conn.execute(
        """SELECT failed, qc_volume FROM fact_day_project
           WHERE project=? AND date<? AND qc_volume>=? ORDER BY date DESC LIMIT ?""",
        (project, date, MIN_SAMPLE, limit),
    ).fetchall()
    return [M.rate(r["failed"], r["qc_volume"]) for r in reversed(rows)]


def _history_series(conn, project: str, date: str,
                    limit: int = 30) -> tuple[list[str], list[float]]:
    """带日期的历史错误率序列（含当天），CUSUM 与注册表都用它。"""
    rows = conn.execute(
        """SELECT date, failed, qc_volume FROM fact_day_project
           WHERE project=? AND date<=? ORDER BY date DESC LIMIT ?""",
        (project, date, limit),
    ).fetchall()
    ordered = list(reversed(rows))
    return ([r["date"] for r in ordered],
            [M.rate(r["failed"], r["qc_volume"]) for r in ordered])


def build_brief(conn, date: str, window: int = 7, registry=None) -> DailyBrief:
    days = store.dates(conn)
    if date not in days:
        raise ValueError(f"指标库里没有 {date}；可用日期：{', '.join(days[-5:])}")

    rows = store.day_rows(conn, date)
    dims = {r["project"]: r for r in conn.execute("SELECT * FROM dim_project")}
    brief = DailyBrief(date=date, window=window)

    sw = cal.same_weekday(conn, date)
    for row in rows:
        project = row["project"]
        dim = dims.get(project)
        pb = ProjectBrief(
            project=project,
            side=(dim["side"] if dim else ""),
            scene=(dim["scene"] if dim else ""),
            qc_volume=row["qc_volume"], passed=row["passed"], failed=row["failed"],
            optimize=row["optimize"], pending=row["pending"],
            business_fail=row["business_fail"], infra_fail=row["infra_fail"],
            reason_marks=row["reason_marks"],
        )
        base_rows = _baseline_rows(conn, project, date, window)
        base_dates = [r["date"] for r in base_rows]
        base_volume = sum(r["qc_volume"] for r in base_rows)
        base_failed = sum(r["failed"] for r in base_rows)
        pb.base_volume, pb.base_failed = base_volume, base_failed
        verdict, ci, base_ci, delta, effect = _verdict(
            pb.failed, pb.qc_volume, base_failed, base_volume)
        pb.verdict, pb.ci, pb.base_ci = verdict, ci, base_ci
        pb.fail_rate = M.rate(pb.failed, pb.qc_volume)
        pb.base_rate = M.rate(base_failed, base_volume)
        pb.delta_pp = delta * 100
        pb.effect = effect

        history = _history_rates(conn, project, date)
        pb.z = M.robust_z(pb.fail_rate, history) if len(history) >= MIN_POINTS else None
        pb.z_verdict = M.z_label(pb.z)

        # 原因与漂移（复用上面取过的 base_dates，不再重复查 fact_day_project）
        base_marks, _ = _baseline_reasons(conn, project, date, window, days=base_dates)
        base_total = sum(base_marks.values())
        today_rows = conn.execute(
            """SELECT category, reason1, calls, marks FROM fact_reason
               WHERE date=? AND project=? ORDER BY marks DESC""",
            (date, project),
        ).fetchall()
        today_total = sum(r["marks"] for r in today_rows)
        all_keys = {(r["category"], r["reason1"]) for r in today_rows} | set(base_marks)
        drift: list[ReasonStat] = []
        for cat, reason in all_keys:
            marks = next((r["marks"] for r in today_rows
                          if r["category"] == cat and r["reason1"] == reason), 0)
            calls = next((r["calls"] for r in today_rows
                          if r["category"] == cat and r["reason1"] == reason), 0)
            share = M.rate(marks, today_total)
            bshare = M.rate(base_marks.get((cat, reason), 0), base_total)
            delta_pp = (share - bshare) * 100
            if abs(delta_pp) < 5 or today_total == 0:
                tag = "平稳"
            elif delta_pp > 0:
                tag = "占比上升"
            else:
                tag = "占比下降"
            drift.append(ReasonStat(cat, reason, calls, share, bshare, delta_pp, tag))

        pb.reasons = [s for s in drift if s.calls > 0]
        pb.reasons.sort(key=lambda s: (-s.share, s.reason1))
        pb.drift = sorted([s for s in drift if s.calls > 0], key=lambda s: -abs(s.delta_pp))
        pb.families = [dict(r) for r in store.families(conn, date, project)]
        # 归因：把 Δ 拆到原因上。不显著 / 样本不足时它会自己拒绝，这里不做二次判断。
        pb.attrib = attrib_mod.decompose(conn, date, project, window=window)

        # 派生指标（注册表）+ 变点 + 上周同日
        hist_dates, hist_rates = _history_series(conn, project, date)
        pb.derived = (metrics_mod.snapshot(conn, project, hist_dates, registry)
                      if registry and hist_dates else {})
        pb.cusum = changepoint.detect(hist_rates)
        pb.cusum_text = changepoint.describe(pb.cusum, hist_dates)

        if sw:
            sw_row = conn.execute(
                "SELECT qc_volume, failed FROM fact_day_project WHERE date=? AND project=?",
                (sw, project),
            ).fetchone()
            if sw_row and sw_row["qc_volume"]:
                pb.sw_date = sw
                pb.sw_rate = M.rate(sw_row["failed"], sw_row["qc_volume"])
                pb.sw_delta_pp = (pb.fail_rate - pb.sw_rate) * 100

        brief.projects.append(pb)
        for attr in ("qc_volume", "passed", "failed", "optimize", "pending",
                     "business_fail", "infra_fail"):
            setattr(brief, attr, getattr(brief, attr) + getattr(pb, attr))

    # 全局：按统一全局日期窗口计算基线，避免新老项目基线天数不等造成权重失真
    base_volume, base_failed, base_days = _global_baseline(conn, date, window)
    brief.baseline_days = base_days
    verdict, ci, base_ci, delta, _ = _verdict(brief.failed, brief.qc_volume, base_failed, base_volume)
    brief.verdict, brief.ci, brief.base_ci = verdict, ci, base_ci
    brief.fail_rate = M.rate(brief.failed, brief.qc_volume)
    brief.base_rate = M.rate(base_failed, base_volume)
    brief.delta_pp = delta * 100

    brief.recon_bad = [dict(r) for r in store.recon_failures(conn, date)]
    brief.coverage = coverage(conn, date)
    brief.same_weekday = sw or ""
    brief.calendar_gaps = cal.gaps(conn, _shift(conn, date, 14), date)
    brief.checks = quality.run(conn, date)
    brief.qa = quality.summary(brief.checks)
    brief.blocked = brief.qa["blocked"]
    if brief.blocked:
        # 数字本身不可信时，顶层裁决必须改口，不能让错误结论挂在最显眼的位置
        brief.verdict = "结论阻断"
    brief.notes = _notes(brief, conn)
    for p in brief.projects:
        p.contrib = M.rate(p.failed, brief.failed)
    brief.projects.sort(key=lambda p: (-p.fail_rate, p.project))
    brief.project_split = attrib_mod.project_split(conn, date, window)
    brief.attrib_headline = attrib_mod.summary(
        [p.attrib for p in brief.projects if p.attrib is not None])
    brief.plain = plain_verdict(brief)
    return brief


def plain_verdict(brief: DailyBrief) -> dict:
    """给人看的一句话结论 —— 终端摘要和看板首屏共用。

    返回 ``{level, head, sub}``。``level`` 只决定颜色/符号，不是数学判断。

    为什么需要它：``verdict`` 里的「差异不显著」「样本不足」对业务方是黑话。
    他们要的是「今天到底行不行、要不要管」。所以这里把统计结论翻译成两句人话，
    并且把「不能下结论」的原因说清楚 —— 首次使用时库里只有一天数据，
    基线是空的，页面上写「基线 0.00%（0 天）」会让人以为错误率真的是 0。
    """
    if brief.blocked:
        return {
            "level": "bad",
            "head": "数据有问题，今天这版结论不能用",
            "sub": "质量检查没通过（对账或计数不一致），先查数据，别拿这版去汇报",
        }
    if brief.baseline_days == 0:
        return {
            "level": "warn",
            "head": f"今天 {brief.qc_volume} 通质检，错误率 {brief.fail_rate * 100:.2f}%，"
                    f"但还没有基线",
            "sub": "库里只有一天数据，算不出「比平时好还是差」。再跑几天就能对比了",
        }
    if brief.qc_volume < MIN_SAMPLE:
        return {
            "level": "warn",
            "head": f"今天只有 {brief.qc_volume} 通质检，样本太少",
            "sub": f"少于 {MIN_SAMPLE} 通时任何比率都不可靠，今天不下结论",
        }

    head = (f"今天 {brief.qc_volume} 通质检里有 {brief.failed} 条不通过，"
            f"错误率 {brief.fail_rate * 100:.2f}%")
    base = f"{brief.base_rate * 100:.2f}%"
    delta = abs(brief.delta_pp)
    trend = "高" if brief.delta_pp > 0 else "低"
    if brief.verdict in ("持平", "差异不显著"):
        return {"level": "mute", "head": head,
                "sub": f"比近 {brief.window} 天平均（{base}）{trend} {delta:.2f} 个百分点，属正常波动"}
    if brief.verdict == "改善":
        return {"level": "ok", "head": head,
                "sub": f"比近 {brief.window} 天平均（{base}）低 {delta:.2f} 个百分点，明显好转"}
    if "恶化" in brief.verdict:
        return {"level": "bad", "head": head,
                "sub": f"比近 {brief.window} 天平均（{base}）高 {delta:.2f} 个百分点，明显变差"}
    return {"level": "mute", "head": head,
            "sub": f"近 {brief.window} 天平均 {base}，差 {brief.delta_pp:+.2f} 个百分点"}


def _shift(conn, date: str, days_back: int) -> str:
    """报告日往前推 N 个自然日。日历表覆盖全区间，所以直接算日期，不用回退到有数日。"""
    from datetime import date as _d, timedelta
    return (_d.fromisoformat(date) - timedelta(days=days_back)).isoformat()


def coverage(conn, date: str) -> dict:
    """数据覆盖：报告日（含）之前有多少天真的有数 —— 趋势图和口径说明都不能偷看未来。"""
    days = [d for d in store.dates(conn) if d <= date]
    recent = days[-14:]
    per_project: dict[str, list[str]] = {}
    for row in conn.execute(
        """SELECT project, GROUP_CONCAT(date) d FROM fact_day_project
           WHERE date>=? AND date<=? GROUP BY project""",
        (recent[0] if recent else date, date),
    ):
        per_project[row["project"]] = sorted(row["d"].split(","))
    return {"recent_days": recent, "per_project": per_project, "total_days": len(days)}


def _notes(brief: DailyBrief, conn) -> list[str]:
    """把「必须提醒人」的事写成人话，每条都带数字，不带形容词。"""
    notes: list[str] = []
    thin = [p for p in brief.projects if p.qc_volume < MIN_SAMPLE]
    if thin:
        notes.append(
            "样本不足，比率不可用于比较：" +
            "、".join(f"{p.project}({p.qc_volume}通)" for p in thin)
        )
    drifted = []
    for p in brief.projects:
        for s in p.drift:
            if s.verdict == "占比上升" and s.delta_pp >= 15 and s.calls >= 2:
                drifted.append(f"{p.project}/{s.reason1}+{s.delta_pp:.0f}pp")
    if drifted:
        notes.append("原因结构明显变化：" + "；".join(drifted[:5]))

    drifting = [f"{p.project} {p.cusum_text}" for p in brief.projects
                if p.cusum.get("triggered")]
    if drifting:
        notes.append("累积漂移（CUSUM）：" + "；".join(drifting))

    if brief.calendar_gaps:
        notes.append(
            "工作日无导出：" +
            "、".join(f"{g['date'][5:]}({'一二三四五六日'[g['weekday']]})"
                      for g in brief.calendar_gaps[:6]) +
            (" 等 %d 天" % len(brief.calendar_gaps) if len(brief.calendar_gaps) > 6 else "")
        )

    rows = conn.execute(
        "SELECT project, pending, qc_volume FROM fact_day_project WHERE date=?", (brief.date,)
    ).fetchall()
    heavy = [r for r in rows if M.rate(r["pending"], r["pending"] + r["qc_volume"]) >= 0.3]
    if heavy:
        notes.append(
            "待质检占比偏高（>30%，导出可能不全）：" +
            "、".join(f"{r['project']} {r['pending']}条" for r in heavy)
        )
    if brief.recon_bad:
        notes.append(f"与日报对账失败 {len(brief.recon_bad)} 项 —— 先查口径，别用这版做结论")
    return notes


def trend(conn, project: str | None = None, days: int = 14,
          until: str | None = None) -> list[dict]:
    """近 N 天序列（项目=None 表示合计），``until`` 之前的最后 N 个有数日。

    ``until`` 必须传报告日 —— 否则给 11-05 出简报时会把 11-24 的数据画进「近 14 天」，
    那就成了用未来数据解释过去。
    """
    all_days = [d for d in store.dates(conn) if not until or d <= until]
    if not all_days:
        return []
    since = all_days[-days] if len(all_days) >= days else all_days[0]
    out: list[dict] = []
    prev_rate: float | None = None
    for row in store.series(conn, project, since, until):
        rate = M.rate(row["failed"], row["qc_volume"])
        out.append({
            "date": row["date"],
            "qc_volume": row["qc_volume"],
            "passed": row["passed"],
            "failed": row["failed"],
            "optimize": row["optimize"],
            "pending": row["pending"],
            "fail_rate": rate,
            "ci": M.wilson(row["failed"], row["qc_volume"]),
            "wow_pp": (rate - prev_rate) * 100 if prev_rate is not None else None,
        })
        prev_rate = rate
    return out
