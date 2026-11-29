# -*- coding: utf-8 -*-
"""归因：把「今天差了多少」拆成「谁贡献的、为什么贡献」。

上游日报和简报都只回答第一个问题（Δ 几个 pp）。运营接着一定会追问两层：

1. **是谁** —— 项目层：Δ 里每个项目占几个 pp；
2. **为什么** —— 原因层：每个原因的贡献里，多少是「环境整体变坏、按原有结构摊给它」，
   多少是「它自己的占比真的上升了」。

第 2 层是这一版的重点。只看「占比上升 15pp」会得出错误结论：整体翻倍时，
所有原因占比都不变，但每一个都在贡献恶化。反过来，某个原因占比上升，
但整体在改善时它也可能是唯一的坏消息。所以必须做双重分解。

公式（原因层，shift-share）
--------------------------
    contrib_r = level_r + mix_r
    level_r   = w_r,base × (p_today − p_base)      整体效应：按基线结构分摊整体变化
    mix_r     = p_today × (w_r,today − w_r,base)   结构效应：该原因自身占比漂移

    p = 错误率 = 不通过 / 质检量
    w = 该原因的标记数 / 全部原因标记数（归一在标记上，不归一在不通过数上）

两项相加 = p_t·w_t − p_b·w_b，对 r 求和严格等于 Δ。这两个恒等式在
``tests/test_quant_layer.py`` 里有断言 —— 因为分解最容易出的错就是「加起来对不上」，
而且对不上时程序不会报错，人也不会发现。

为什么 w 归一在「标记数」而不是「不通过数」
------------------------------------------
一条通话可以打多个标签（业务+基建双计），所以 Σcalls ≥ failed，无法归一。
Σmarks 是分节合计，天然可以归一。代价是：未打标签的不通过会被「按比例摊到
各原因上」，所以本模块额外输出 ``label_coverage``（= Σmarks / failed），
覆盖率低时明确降级可信度，而不是假装归因完整。

诚实性约定
----------
* 整体 Δ 不显著（95% Wilson 区间重叠）时**拒绝分解**。拆出来的每一项都是噪声，
  排名等于骗人。此时 ``verdict = "不下分解"``，``items`` 为空。
* 基线或当日完全没有原因标注时**拒绝分解** —— 分母是 0，任何数字都是编的。
* 不给单项置信区间。分解项之间不独立，单独引用会误导；只给「硬 / 中 / 薄」样本分级。
* 残差不为 0 就明说，不抹平。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import measures as M

MIN_SAMPLE = 20          # 与 analyze.MIN_SAMPLE 保持一致（有测试锁住）
MIN_DELTA_PP = 0.5       # 差不到半个百分点，分解没有业务意义
MIN_BASE_DAYS = 2        # 基线至少两天，否则基线本身就是单日噪声

HARD_CALLS = 5           # 今日涉及通话 ≥5 条算「硬」
MID_CALLS = 3

# 原因贡献的分类，决定运营该不该动手
KIND_NEW = "新出现"        # 基线完全没有，今天冒出来
KIND_GONE = "已消失"       # 基线有，今天没了（贡献为负，好事）
KIND_STRUCT = "结构性问题"  # 一半以上贡献来自自身占比上升 —— 该查这个原因
KIND_MIXED = "整体+结构"   # 整体和自身都有份
KIND_FOLLOW = "跟随整体"   # 占比没升，纯粹被整体拖累 —— 别在这个原因上找根因
KIND_RELIEF = "随整体改善"  # 改善日：环境整体好转，按原结构跟着降
KIND_SELF_DOWN = "自身改善"  # 改善日：它自己的占比真的降了
KIND_FLAT = "无明显贡献"


@dataclass
class ReasonAttrib:
    """单个原因对 Δ 的贡献。``contrib_pp = level_pp + mix_pp`` 恒成立。"""

    category: str
    reason1: str
    today_calls: int
    base_calls: int
    today_marks: int
    base_marks: int
    today_share: float
    base_share: float
    level_pp: float
    mix_pp: float
    contrib_pp: float
    kind: str
    confidence: str

    @property
    def key(self) -> str:
        return f"{self.category}/{self.reason1}"

    @property
    def share_delta_pp(self) -> float:
        return (self.today_share - self.base_share) * 100

    @property
    def share_text(self) -> str:
        return f"{self.base_share * 100:.0f}%→{self.today_share * 100:.0f}%"


@dataclass
class ProjectShare:
    """单个项目对整体 Δ 的贡献。所有 ``contrib_pp`` 之和 = 整体 Δ。"""

    project: str
    today_failed: int
    base_failed: int
    today_volume: int
    base_volume: int
    contrib_pp: float
    share_of_delta: float      # 占总 Δ 的比例，仅用于排序，不参与加总
    project_verdict: str = ""
    rate_effect_pp: float = 0.0   # 自身错误率变化（率效应）
    mix_effect_pp: float = 0.0    # 质检量占比变化（结构效应）


@dataclass
class Attribution:
    """一个项目·一天的归因结果。"""

    date: str
    project: str
    window: int = 7
    qc_volume: int = 0
    failed: int = 0
    base_volume: int = 0
    base_failed: int = 0
    base_days: int = 0
    today_rate: float = 0.0
    base_rate: float = 0.0
    delta_pp: float = 0.0
    verdict: str = "样本不足"
    note: str = ""
    label_coverage: float = 0.0     # Σmarks / failed，1.0 表示每条不通过都有标签
    explained_pp: float = 0.0       # Σ contrib_pp
    residual_pp: float = 0.0        # Δ − explained，正常应≈0
    items: list[ReasonAttrib] = field(default_factory=list)
    headline: str = ""

    @property
    def direction(self) -> str:
        return "恶化" if self.delta_pp > 0 else "改善"

    @property
    def decomposable(self) -> bool:
        return self.verdict == "可分解"

    @property
    def top(self) -> list[ReasonAttrib]:
        """正向贡献前三个 —— 汇报时只需要这三个。"""
        return [i for i in self.items if i.contrib_pp > 0][:3]


# ------------------------------------------------------------------ 查询
def _reason_counts(conn, project: str, dates: list[str]) -> dict[tuple[str, str], tuple[int, int]]:
    """返回 {(category, reason1): (calls, marks)}，calls 与 marks 都按多天求和。"""
    if not dates:
        return {}
    q = ",".join("?" * len(dates))
    out: dict[tuple[str, str], tuple[int, int]] = {}
    for row in conn.execute(
        f"""SELECT category, reason1, SUM(calls) calls, SUM(marks) marks
            FROM fact_reason
            WHERE project=? AND date IN ({q})
            GROUP BY category, reason1""",
        [project, *dates],
    ):
        out[(row["category"], row["reason1"])] = (row["calls"] or 0, row["marks"] or 0)
    return out


def _base_rows(conn, project: str, date: str, window: int) -> list:
    """基线：``date`` 之前最近 window 个有数日。与 analyze._baseline 口径一致。"""
    return conn.execute(
        """SELECT date, qc_volume, failed FROM fact_day_project
           WHERE project=? AND date<? ORDER BY date DESC LIMIT ?""",
        (project, date, window),
    ).fetchall()


# ------------------------------------------------------------------ 原因层
def _kind(contrib: float, level: float, mix: float,
          today_marks: int, base_marks: int) -> str:
    """contrib / level / mix 都是「比率」，不是 pp。"""
    if base_marks == 0 and today_marks > 0:
        return KIND_NEW
    if today_marks == 0:
        return KIND_GONE
    if abs(contrib) < MIN_DELTA_PP / 100:
        return KIND_FLAT
    if contrib > 0:
        if mix <= 0:
            return KIND_FOLLOW
        if mix >= 0.5 * contrib:
            return KIND_STRUCT
        return KIND_MIXED
    # 改善方向：要分清是「环境整体好了」还是「它自己真的少了」
    if level < 0 and abs(level) >= abs(mix):
        return KIND_RELIEF
    return KIND_SELF_DOWN


def _confidence(today_calls: int, base_calls: int) -> str:
    """样本分级用白话，别让业务方去猜「硬 / 薄」是什么意思。"""
    if today_calls >= HARD_CALLS and base_calls >= HARD_CALLS:
        return "足"
    if today_calls >= MID_CALLS:
        return "一般"
    return "少"


def decompose(conn, date: str, project: str, window: int = 7) -> Attribution:
    """把单个项目当天的 Δ 分解到原因上。

    不显著就拒绝分解 —— 这是本模块最重要的一条，别改成「总能给出排名」。
    """
    row = conn.execute(
        "SELECT qc_volume, failed FROM fact_day_project WHERE date=? AND project=?",
        (date, project),
    ).fetchone()
    if row is None:
        raise ValueError(f"指标库里没有 {date} / {project}")

    bases = _base_rows(conn, project, date, window)
    vt, ft = row["qc_volume"] or 0, row["failed"] or 0
    vb = sum(r["qc_volume"] or 0 for r in bases)
    fb = sum(r["failed"] or 0 for r in bases)

    pt, pb = M.rate(ft, vt), M.rate(fb, vb)
    attr = Attribution(
        date=date, project=project, window=window,
        qc_volume=vt, failed=ft, base_volume=vb, base_failed=fb, base_days=len(bases),
        today_rate=pt, base_rate=pb, delta_pp=(pt - pb) * 100,
    )
    today = _reason_counts(conn, project, [date])
    tt = sum(m for _, m in today.values())
    attr.label_coverage = 1.0 if ft == 0 else M.rate(tt, ft)

    # 闸门 1：样本
    if vt < MIN_SAMPLE or vb < MIN_SAMPLE or len(bases) < MIN_BASE_DAYS:
        attr.verdict = "样本不足"
        attr.note = (f"质检量 今日 {vt} / 基线 {vb}（{len(bases)} 天），"
                     f"不足 {MIN_SAMPLE} 通或基线不足 {MIN_BASE_DAYS} 天，不做归因")
        attr.headline = f"{project}：{attr.verdict}，{attr.note}"
        return attr

    # 闸门 2：显著性。不显著就不排序，这是防止「拿噪声当结论」的核心。
    if M.ci_overlap(M.wilson(ft, vt), M.wilson(fb, vb)):
        attr.verdict = "不下分解"
        attr.note = ("整体差异不显著（95% Wilson 区间重叠），"
                     "此时把 Δ 拆到原因上属于过度解读，不排名")
        attr.headline = f"{project}：差异不显著（{attr.delta_pp:+.1f}pp），不归因"
        return attr

    # 闸门 3：差异太小，拆了也没业务价值
    if abs(attr.delta_pp) < MIN_DELTA_PP:
        attr.verdict = "差异过小"
        attr.note = f"整体差 {attr.delta_pp:+.2f}pp，小于 {MIN_DELTA_PP}pp，不做归因"
        attr.headline = f"{project}：{attr.verdict}，{attr.note}"
        return attr

    # 闸门 4：原因标注本身的覆盖（仅在确实有不通过却无任何原因标注时才判缺失；
    # 当日 0 条不通过属于彻底清零改善，不是「未打标签」）
    base = _reason_counts(conn, project, [r["date"] for r in bases])
    tb = sum(m for _, m in base.values())
    if (ft > 0 and tt == 0) or (fb > 0 and tb == 0) or (tt == 0 and tb == 0):
        attr.verdict = "原因标注缺失"
        attr.note = (f"当日原因标记 {tt} 条、基线 {tb} 条，存在未标注一侧，"
                     f"份额无法归一，只做项目层分解")
        attr.headline = f"{project}：{attr.verdict}，{attr.note}"
        return attr

    # 正式分解
    attr.verdict = "可分解"
    items: list[ReasonAttrib] = []
    for key in set(today) | set(base):
        cat, reason = key
        tc, tm = today.get(key, (0, 0))
        bc, bm = base.get(key, (0, 0))
        wt = (tm / tt) if tt > 0 else 0.0
        wb = (bm / tb) if tb > 0 else 0.0
        level = wb * (pt - pb)
        mix = pt * (wt - wb)
        contrib = level + mix
        items.append(ReasonAttrib(
            category=cat, reason1=reason,
            today_calls=tc, base_calls=bc, today_marks=tm, base_marks=bm,
            today_share=wt, base_share=wb,
            level_pp=level * 100, mix_pp=mix * 100, contrib_pp=contrib * 100,
            kind=_kind(contrib, level, mix, tm, bm),
            confidence=_confidence(tc, bc),
        ))

    items.sort(key=lambda i: (-i.contrib_pp, -i.today_calls, i.reason1))
    attr.items = items
    attr.explained_pp = sum(i.contrib_pp for i in items)
    attr.residual_pp = attr.delta_pp - attr.explained_pp
    if abs(attr.residual_pp) > 0.01:
        # 正常情况恒等式成立；不成立说明口径被改过，必须让人看见
        attr.note = f"分解残差 {attr.residual_pp:+.2f}pp 未归入任何原因，请查口径"
    if ft > 0 and attr.label_coverage < 0.6:
        extra = (f"原因标记覆盖 {attr.label_coverage * 100:.0f}% 的不通过，"
                 f"未标注部分按比例摊到各原因，结论偏软")
        attr.note = f"{attr.note}；{extra}" if attr.note else extra
    attr.headline = _headline(attr)
    return attr


def _headline(attr: Attribution) -> str:
    """一句话结论。改善日和恶化日要说不同的话 —— 改善日容易漏掉「反向冒出」的那一项。"""
    head = f"{attr.project} {attr.direction} {abs(attr.delta_pp):.1f}pp"
    if attr.delta_pp < 0:
        # items 是按贡献降序排的，改善日要反过来取最负的两个，否则会把 -0.8pp 当成主因
        relief = sorted([i for i in attr.items if i.contrib_pp <= -0.5],
                        key=lambda x: x.contrib_pp)[:2]
        risk = [i for i in attr.items if i.contrib_pp >= 0.5][:1]
        text = head
        if relief:
            text += "，主要来自 " + "、".join(
                f"{i.reason1} {i.contrib_pp:+.1f}pp（{i.kind}）" for i in relief)
        if risk:
            text += "；但 " + "、".join(
                f"{i.reason1} {i.contrib_pp:+.1f}pp（{i.kind}）" for i in risk) + " 反向上升"
        return text

    tops = attr.top
    if not tops:
        return head + "，但没有单一原因贡献超过 0.5pp（分散型恶化）"
    parts = []
    for i in tops:
        detail = f"，{i.share_text}" if i.kind in (KIND_STRUCT, KIND_MIXED) else ""
        parts.append(f"{i.reason1} {i.contrib_pp:+.1f}pp（{i.kind}{detail}，样本{i.confidence}）")
    return head + "：" + "、".join(parts) + f"；合计 {attr.explained_pp:+.1f}pp"


# ------------------------------------------------------------------ 项目层
def project_split(conn, date: str, window: int = 7) -> dict:
    """把整体 Δ 分解到项目（统一全局日期窗口 + 纳入基线有数但当日缺席的项目）。

    ``contrib_p = f_p,t/V_t − f_p,b/V_b = rate_effect + mix_effect``，
    对全部项目 p 求和严格等于整体 Δ。
    """
    rows = conn.execute(
        "SELECT project, qc_volume, failed FROM fact_day_project WHERE date=? ORDER BY project",
        (date,),
    ).fetchall()
    if not rows:
        raise ValueError(f"指标库里没有 {date}")

    today_map = {r["project"]: (int(r["qc_volume"] or 0), int(r["failed"] or 0)) for r in rows}
    vt = sum(v for v, _ in today_map.values())
    ft = sum(f for _, f in today_map.values())

    base_day_rows = conn.execute(
        "SELECT DISTINCT date FROM fact_day_project WHERE date<? ORDER BY date DESC LIMIT ?",
        (date, window),
    ).fetchall()
    base_dates = [r["date"] for r in base_day_rows]
    per_base: dict[str, tuple[int, int]] = {}
    if base_dates:
        q = ",".join("?" * len(base_dates))
        for br in conn.execute(
            f"""SELECT project, SUM(qc_volume) v, SUM(failed) f
                FROM fact_day_project WHERE date IN ({q}) GROUP BY project""",
            base_dates,
        ):
            per_base[br["project"]] = (int(br["v"] or 0), int(br["f"] or 0))
    vb = sum(v for v, _ in per_base.values())
    fb = sum(f for _, f in per_base.values())

    pt, pb = M.rate(ft, vt), M.rate(fb, vb)
    delta_pp = (pt - pb) * 100
    enough_sample = vt >= MIN_SAMPLE and vb >= MIN_SAMPLE and len(base_dates) >= MIN_BASE_DAYS
    significant = enough_sample and not M.ci_overlap(M.wilson(ft, vt), M.wilson(fb, vb))

    items: list[ProjectShare] = []
    for proj in sorted(set(today_map) | set(per_base)):
        tv, tf = today_map.get(proj, (0, 0))
        bv, bf = per_base.get(proj, (0, 0))
        contrib = M.rate(tf, vt) - M.rate(bf, vb)
        wt, wb = M.rate(tv, vt), M.rate(bv, vb)
        if tv > 0 and bv > 0:
            p_t, p_b = M.rate(tf, tv), M.rate(bf, bv)
            rate_eff = wb * (p_t - p_b)
            mix_eff = p_t * (wt - wb)
        else:
            rate_eff = 0.0
            mix_eff = contrib
        items.append(ProjectShare(
            project=proj,
            today_failed=tf, base_failed=bf,
            today_volume=tv, base_volume=bv,
            contrib_pp=contrib * 100,
            share_of_delta=M.rate(contrib, pt - pb),
            rate_effect_pp=rate_eff * 100,
            mix_effect_pp=mix_eff * 100,
        ))
    items.sort(key=lambda i: -i.contrib_pp)

    explained = sum(i.contrib_pp for i in items)
    if not enough_sample:
        verdict = "样本不足"
    elif significant and abs(delta_pp) >= MIN_DELTA_PP:
        verdict = "可分解"
    else:
        verdict = "不下分解"
    return {
        "date": date,
        "delta_pp": delta_pp,
        "verdict": verdict,
        "items": items,
        "residual_pp": delta_pp - explained,
        "qc_volume": vt,
        "failed": ft,
        "base_volume": vb,
        "base_failed": fb,
    }


NO_ATTR = "无可分解项"   # 哨兵值：调用方据此判断「今天没东西可拆」

# 为什么没拆 —— 内部枚举名（「不下分解」）不能直接给业务方看
PLAIN_NO_ATTR = {
    "不下分解": "今天的差异都在统计误差内，拆到原因属于过度解读",
    "样本不足": "今天样本太少，拆到原因不可靠",
    "差异过小": "今天的差异太小，拆到原因没有业务意义",
    "原因标注缺失": "不通过的通话没打原因标签，拆不出来",
    "基线缺原因标注": "基线那几天没打原因标签，拆不出来",
    "结论阻断": "数据没通过质量检查，归因不可用",
}


def no_attr_note(attributions: list[Attribution]) -> str:
    """把「不拆到原因」的理由说成一句人话，多项目去重后合并。"""
    verdicts: list[str] = []
    for a in attributions:
        if a is not None and not a.decomposable and a.verdict not in verdicts:
            verdicts.append(a.verdict)
    texts = [PLAIN_NO_ATTR.get(v, v) for v in verdicts]
    return "；".join(texts)


def summary(attributions: list[Attribution]) -> str:
    """多项目一句话汇总，供简报顶部使用（不带「归因：」前缀，调用方自己加）。"""
    bad = [a for a in attributions if a.verdict == "可分解" and a.delta_pp > 0]
    if not bad:
        ok = [a for a in attributions if a.verdict == "可分解"]
        return "；".join(a.headline for a in ok) if ok else NO_ATTR
    return "；".join(a.headline for a in bad)
