# -*- coding: utf-8 -*-
"""量化中间层自测（不依赖真实数据，也不联网）。

跑法：
    python tests/test_quant_layer.py

覆盖点，都是「改坏了不会报错、只会悄悄给错结论」的地方：

1. 表达式引擎的滚动窗口语义（含当前点、样本不足照算、除零给空值）；
2. 指标注册表：依赖拓扑、循环依赖检测；
3. 日历：工作日缺口与周末的区分；
4. 质量闸门：对账不一致必须阻断；
5. 前视偏差自检本身是否有效（注入 bug 必须被抓到）；
6. Markdown 表格转义（竖线不能把列截断）。
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quant import analyze, attrib, calendar as cal, expr as E, guard  # noqa: E402
from quant import metrics as MM, quality, render, schema, store  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


# ---------------------------------------------------------------- 1 表达式
def test_expr() -> None:
    print("[expr] 滚动算子语义")
    xs = [1.0, 2.0, 3.0, 4.0, 5.0]
    env = {"x": xs}
    check("Mean(x,2) 含当前点", E.evaluate("Mean($x, 2)", env) == [1.0, 1.5, 2.5, 3.5, 4.5])
    check("窗口不足照算（min_periods=1）", E.evaluate("Mean($x, 3)", env)[0] == 1.0)
    check("Ref 取上一期", E.evaluate("Ref($x, 1)", env) == [None, 1.0, 2.0, 3.0, 4.0])
    check("Ref 负值取未来", E.evaluate("Ref($x, -1)", env) == [2.0, 3.0, 4.0, 5.0, None])
    check("Slope 每期 +1", E.evaluate("Slope($x, 3)", env)[-1] == 1.0)
    check("Rank 末位=1", E.evaluate("Rank($x, 5)", env)[-1] == 1.0)
    check("除零给空值", E.evaluate("$x / $zero", {"x": xs, "zero": [0.0] * 5})[0] is None)
    check("未知变量报错", _raises(lambda: E.evaluate("$nope", env)))
    check("未知算子报错", _raises(lambda: E.evaluate("Evil($x, 2)", env)))
    check("不支持语法报错", _raises(lambda: E.evaluate("[1,2]", env)))


def _raises(fn) -> bool:
    try:
        fn()
    except E.ExprError:
        return True
    except Exception:
        return False
    return False


# ---------------------------------------------------------------- 2 注册表
def test_registry() -> None:
    print("[metrics] 注册表")
    reg = MM.load(ROOT / "quant" / "metrics.yaml")
    ids = {m.id for m in reg}
    check("metrics.yaml 可解析", len(reg) >= 5, f"got {len(reg)}")
    check("含 fail_rate", "fail_rate" in ids)
    check("依赖可解析", all(E.dependencies(m.expr) for m in reg if m.id != "fail_rate"))

    env = {"failed": [2.0, 3.0, 4.0], "qc_volume": [30.0, 30.0, 30.0],
           "passed": [28.0] * 3, "optimize": [0.0] * 3, "pending": [0.0] * 3,
           "business_fail": [2.0] * 3, "infra_fail": [0.0] * 3,
           "reason_marks": [2.0] * 3, "records": [30.0] * 3}
    out = MM.compute(env, reg)
    check("compute 出全部指标", set(out) == ids)
    check("fail_rate 正确", abs(out["fail_rate"][-1] - 4 / 30) < 1e-9)

    cyclic = [MM.Metric("a", "a", "$b + 1"), MM.Metric("b", "b", "$a + 1")]
    check("循环依赖报错", _raises_expr(lambda: MM.compute(env, cyclic)))


def _raises_expr(fn) -> bool:
    try:
        fn()
    except E.ExprError:
        return True
    except Exception:
        return False
    return False


# ---------------------------------------------------------------- 3 日历
def test_calendar() -> None:
    print("[calendar] 缺口分类")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # 2026-11-02(一) 11-04(三) 有导出，11-03(二) 缺，中间夹周末
        for stamp in ("261102", "261104", "261105"):
            (root / stamp).mkdir()
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        schema.init_db(conn)
        for d, proj in (("2026-11-02", "P1"), ("2026-11-04", "P1"), ("2026-11-05", "P1")):
            conn.execute(
                "INSERT INTO fact_day_project(date, stamp, project, qc_volume)"
                " VALUES(?,?,?,?)", (d, d[2:4] + d[5:7] + d[8:10], proj, 30))
        conn.commit()
        info = cal.build(conn, root)
        rows = {r["date"]: r["status"] for r in conn.execute("SELECT * FROM dim_calendar")}
        check("有数的日子 = exported", rows["2026-11-02"] == "exported")
        check("工作日缺数据 = missing_weekday", rows.get("2026-11-03") == "missing_weekday")
        check("日历按自然日铺满", info["days"] == 4, f"got {info['days']}")
        gaps = cal.gaps(conn, "2026-11-01", "2026-11-10")
        check("缺口只列工作日", [g["date"] for g in gaps] == ["2026-11-03"])


# ---------------------------------------------------------------- 4 闸门
def _make_db(days: int = 8, start: str = "2026-11-02") -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.init_db(conn)
    d0 = date.fromisoformat(start)
    for i in range(days):
        d = d0 + timedelta(days=i)
        qc, failed = 30, 3 + (i % 3)
        conn.execute(
            "INSERT INTO fact_day_project(date, stamp, project, qc_volume, passed, failed,"
            " optimize, pending, business_fail, infra_fail, reason_marks, records, raw_rows)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (d.isoformat(), d.strftime("%y%m%d"), "P1", qc, qc - failed, failed, 0, 0,
             failed, 0, failed, qc, qc * 30))
        conn.execute(
            "INSERT INTO fact_reason(date, project, category, reason1, calls, marks)"
            " VALUES(?,?,?,?,?,?)",
            (d.isoformat(), "P1", "业务问题", "Prompt与模板问题", failed, failed))
    conn.execute(
        "INSERT INTO dim_project(project, side, scene, first_seen, last_seen)"
        " VALUES('P1','外呼','妥投',?,?)",
        (start, (d0 + timedelta(days=days - 1)).isoformat()))
    conn.commit()
    return conn


def test_quality() -> None:
    print("[quality] 质量闸门")
    conn = _make_db()
    last = conn.execute("SELECT MAX(date) d FROM fact_day_project").fetchone()["d"]
    checks = quality.run(conn, last)
    summary = quality.summary(checks)
    check("干净数据不阻断", not summary["blocked"])

    conn.execute("INSERT INTO recon(date, project, metric, expect, actual, ok)"
                 " VALUES(?,?,?,?,?,0)", (last, "P1", "qc_volume", 31, 30))
    conn.commit()
    checks = quality.run(conn, last)
    summary = quality.summary(checks)
    check("对账不一致 → 阻断", summary["blocked"])
    check("阻断理由可读", any("对账" in m for m in summary["failed_errors"]))

    brief = analyze.build_brief(conn, last)
    check("brief 顶层裁决被改口", brief.verdict == "结论阻断")


# ---------------------------------------------------------------- 5 前视
def test_lookahead_guard() -> None:
    print("[guard] 前视偏差自检是否有效")
    conn = _make_db(days=8)
    last = conn.execute("SELECT MAX(date) d FROM fact_day_project").fetchone()["d"]
    target = (date.fromisoformat(last) - timedelta(days=2)).isoformat()

    ok = guard.verify(conn, target, days=7)
    check("正常代码无前视", ok["ok"], str(ok["diffs"][:2]))

    original = analyze.trend

    def leaky(*args, **kwargs):      # 复现曾经的 bug：忽略 until，偷看未来
        kwargs["until"] = None
        return original(*args, **kwargs)

    analyze.trend = leaky
    try:
        bad = guard.verify(conn, target, days=7)
    finally:
        analyze.trend = original
    check("注入前视能被抓到", not bad["ok"] and bad["diffs"], f"diffs={len(bad['diffs'])}")
    check("抓到的差异定位到 trend", any("trend." in d["key"] for d in bad["diffs"]))

    # 归因也必须在前视闸门半径内：把基线查询改成「不限日期」
    # 用结构明确的 _make_attr_db，避免 _make_db 的等差数据让两种基线巧合相等
    conn_a = _make_attr_db()
    target_a = "2026-11-07"
    original_base = attrib._base_rows

    def leaky_base(conn_, project, date_, window):
        return conn_.execute(
            "SELECT date, qc_volume, failed FROM fact_day_project WHERE project=?",
            (project,)).fetchall()

    attrib._base_rows = leaky_base
    try:
        bad2 = guard.verify(conn_a, target_a, days=7)
    finally:
        attrib._base_rows = original_base
    check("归因前视能被抓到", not bad2["ok"] and bad2["diffs"], f"diffs={len(bad2['diffs'])}")
    check("抓到的差异定位到 attrib",
          any("attrib." in d["key"] for d in bad2.get("diffs", [])),
          str([d["key"] for d in bad2.get("diffs", [])][:3]))


def test_attrib_consistency() -> None:
    """归因的 Δ 必须与简报的 Δ 是同一个数 —— 两处各写一套口径迟早会漂。"""
    print("[attrib] 与简报的 Δ 一致性")
    conn = _make_attr_db()
    today = "2026-11-08"
    brief = analyze.build_brief(conn, today, window=6)
    p = brief.projects[0]
    a = p.attrib
    check("简报 Δ = 归因 Δ", abs(p.delta_pp - a.delta_pp) < 1e-6,
          f"{p.delta_pp} vs {a.delta_pp}")
    check("简报裁决 与 归因可分解性 不矛盾",
          (p.verdict in ("改善", "恶化(显著)")) == a.decomposable,
          f"{p.verdict} / {a.verdict}")
    check("项目层 Δ 与简报整体 Δ 一致",
          abs(brief.project_split["delta_pp"] - brief.delta_pp) < 1e-6,
          f"{brief.project_split['delta_pp']} vs {brief.delta_pp}")
    check("归因 headline 进了简报顶层", bool(brief.attrib_headline), brief.attrib_headline)


# ---------------------------------------------------------------- 6 渲染
def test_render() -> None:
    print("[render] Markdown 转义")
    check("竖线被转义", render._cell("a|b") == "a\\|b")
    check("换行被压平", render._cell("a\nb") == "a b")
    conn = _make_db(days=8)
    last = conn.execute("SELECT MAX(date) d FROM fact_day_project").fetchone()["d"]
    reg = MM.load(ROOT / "quant" / "metrics.yaml")
    brief = analyze.build_brief(conn, last, registry=reg)
    md = render.render_brief_md(brief, analyze.trend(conn, None, days=7, until=last),
                                {}, reg)
    check("简报含质量闸门章节", "质量闸门" in md)
    check("简报含派生指标", "派生指标" in md)
    check("简报含归因章节", "归因" in md)
    bad_rows = [ln for ln in md.splitlines()
                if ln.startswith("|") and ln.count("|") not in (0,) and
                len(ln.split("|")) < 4]
    check("表格列数没被竖线打断", not bad_rows, str(bad_rows[:2]))
    html = render.render_dashboard_html({last: brief}, [], {}, {"days": 8, "projects": 1}, reg)
    check("看板能渲染", "<html" in html and "派生指标" in html)


# ---------------------------------------------------------------- 7 归因
def _make_attr_db():
    """构造一个「整体恶化 + 结构漂移」都可验证的场景。

    基线 6 天：qc=100, failed=10（10%），原因 A 6 条 / B 4 条
    今天    ：qc=100, failed=30（30%），原因 A 22 条 / B 8 条

    手算（p=错误率，w=原因标记占比）：
        Δ = 30% − 10% = +20pp
        A: w 0.60→0.7333, contrib = .3×.7333 − .1×.60 = +16.00pp
           level = .60×.2 = 12.00  mix = .3×.1333 = 4.00
        B: w 0.40→0.2667, contrib = .3×.2667 − .1×.40 = +4.00pp
           level = .40×.2 =  8.00  mix = .3×(−.1333) = −4.00
        合计 20.00pp，且 B 占比下降却仍贡献 +4pp —— 这就是「跟随整体」的定义。
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema.init_db(conn)
    d0 = date(2026, 11, 2)
    plan = [(100, 10, {"A": 6, "B": 4})] * 6 + [(100, 30, {"A": 22, "B": 8})]
    for i, (qc, failed, reasons) in enumerate(plan):
        d = d0 + timedelta(days=i)
        ds = d.isoformat()
        conn.execute(
            "INSERT INTO fact_day_project(date, stamp, project, qc_volume, passed, failed,"
            " optimize, pending, business_fail, infra_fail, reason_marks, records, raw_rows)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ds, d.strftime("%y%m%d"), "P1", qc, qc - failed, failed, 0, 0,
             failed, 0, sum(reasons.values()), qc, qc * 10))
        for reason, n in reasons.items():
            conn.execute(
                "INSERT INTO fact_reason(date, project, category, reason1, calls, marks)"
                " VALUES(?,?,?,?,?,?)", (ds, "P1", "业务问题", reason, n, n))
    conn.execute(
        "INSERT INTO dim_project(project, side, scene, first_seen, last_seen)"
        " VALUES('P1','外呼','妥投','2026-11-02','2026-11-08')")
    conn.commit()
    return conn


def test_attrib() -> None:
    print("[attrib] 归因：可加性与拒绝分解")
    conn = _make_attr_db()
    today = "2026-11-08"
    a = attrib.decompose(conn, today, "P1", window=6)

    check("显著时可分解", a.verdict == "可分解", a.verdict)
    check("Δ = +20pp", abs(a.delta_pp - 20.0) < 1e-9, f"{a.delta_pp}")
    check("恒等式 Σcontrib = Δ", abs(a.explained_pp - a.delta_pp) < 1e-9,
          f"{a.explained_pp} vs {a.delta_pp}")
    check("残差为 0", abs(a.residual_pp) < 1e-9, f"{a.residual_pp}")
    check("每项 level + mix = contrib",
          all(abs(i.level_pp + i.mix_pp - i.contrib_pp) < 1e-9 for i in a.items))
    check("份额归一 Σw = 1", abs(sum(i.today_share for i in a.items) - 1.0) < 1e-9)

    by = {i.reason1: i for i in a.items}
    check("A 贡献 +16pp", abs(by["A"].contrib_pp - 16.0) < 1e-6, f"{by['A'].contrib_pp}")
    check("B 贡献 +4pp", abs(by["B"].contrib_pp - 4.0) < 1e-6, f"{by['B'].contrib_pp}")
    check("B 占比下降 → 判为跟随整体", by["B"].kind == attrib.KIND_FOLLOW, by["B"].kind)
    check("A 有结构成分", by["A"].kind in (attrib.KIND_STRUCT, attrib.KIND_MIXED), by["A"].kind)
    check("按贡献降序", a.items[0].reason1 == "A")
    check("headline 可读", "P1" in a.headline and "pp" in a.headline, a.headline)

    # 口径漂移检测：归因的基线必须与 analyze 的基线完全一致
    brief = analyze.build_brief(conn, today, window=6)
    p = brief.projects[0]
    check("MIN_SAMPLE 与 analyze 一致", attrib.MIN_SAMPLE == analyze.MIN_SAMPLE)
    check("基线与 analyze 同口径",
          (p.base_volume, p.base_failed) == (a.base_volume, a.base_failed),
          f"{(p.base_volume, p.base_failed)} vs {(a.base_volume, a.base_failed)}")

    # 项目层：加总 = 整体 Δ
    split = attrib.project_split(conn, today, window=6)
    check("项目层可加", abs(split["residual_pp"]) < 1e-9, f"{split['residual_pp']}")
    check("项目层 Δ 与原因层一致", abs(split["delta_pp"] - a.delta_pp) < 1e-9)
    check("项目层判可分解", split["verdict"] == "可分解")

    # 闸门 1：样本不足
    conn2 = _make_attr_db()
    conn2.execute("UPDATE fact_day_project SET qc_volume=10, failed=3 WHERE date=?", (today,))
    conn2.commit()
    check("样本不足 → 拒绝",
          attrib.decompose(conn2, today, "P1", window=6).verdict == "样本不足")

    # 闸门 2：差异不显著（区间重叠）
    conn3 = _make_attr_db()
    conn3.execute("UPDATE fact_day_project SET failed=11 WHERE date=?", (today,))
    conn3.commit()
    check("区间重叠 → 不下分解",
          attrib.decompose(conn3, today, "P1", window=6).verdict == "不下分解")

    # 闸门 3：基线没有原因标注，份额无法归一
    conn4 = _make_attr_db()
    conn4.execute("DELETE FROM fact_reason WHERE date<>?", (today,))
    conn4.commit()
    check("基线无标注 → 拒绝",
          attrib.decompose(conn4, today, "P1", window=6).verdict == "原因标注缺失")

    # 新出现 / 已消失
    conn5 = _make_attr_db()
    conn5.execute("DELETE FROM fact_reason WHERE date=? AND reason1='B'", (today,))
    conn5.execute("INSERT INTO fact_reason(date, project, category, reason1, calls, marks)"
                  " VALUES(?,?,?,?,?,?)", (today, "P1", "基建问题", "TTS异常", 8, 8))
    conn5.commit()
    a5 = attrib.decompose(conn5, today, "P1", window=6)
    kinds = {i.reason1: i.kind for i in a5.items}
    check("基线没有的原因是「新出现」", kinds.get("TTS异常") == attrib.KIND_NEW, str(kinds))
    check("今天消失的原因是「已消失」", kinds.get("B") == attrib.KIND_GONE, str(kinds))
    check("删改后仍可加", abs(a5.residual_pp) < 1e-9, f"{a5.residual_pp}")

    # 改善日：不能把最大的改善贡献标成「无明显贡献」
    # 基线 30%（30/100）、今日 5%（5/100）—— 30% 的 CI [21.9,39.7] 与 5% 的 [2.2,11.1] 不重叠
    conn6 = _make_attr_db()
    conn6.execute("UPDATE fact_day_project SET failed=30, passed=70 WHERE date<?", (today,))
    conn6.execute("UPDATE fact_reason SET calls=18, marks=18 WHERE date<? AND reason1='A'", (today,))
    conn6.execute("UPDATE fact_reason SET calls=12, marks=12 WHERE date<? AND reason1='B'", (today,))
    conn6.execute("UPDATE fact_day_project SET failed=5, passed=95 WHERE date=?", (today,))
    conn6.execute("DELETE FROM fact_reason WHERE date=?", (today,))
    for reason, n in (("A", 3), ("B", 2)):
        conn6.execute("INSERT INTO fact_reason(date, project, category, reason1, calls, marks)"
                      " VALUES(?,?,?,?,?,?)", (today, "P1", "业务问题", reason, n, n))
    conn6.commit()
    a6 = attrib.decompose(conn6, today, "P1", window=6)
    check("改善日可分解", a6.verdict == "可分解", a6.verdict)
    check("改善日 Δ = −25pp", abs(a6.delta_pp + 25.0) < 1e-6, f"{a6.delta_pp}")
    check("改善日仍可加", abs(a6.residual_pp) < 1e-9, f"{a6.residual_pp}")
    check("改善日主因判为随整体改善",
          a6.items[0].kind == attrib.KIND_RELIEF, f"{a6.items[0].reason1}/{a6.items[0].kind}")
    check("改善日 headline 说改善", "改善" in a6.headline, a6.headline)


def main() -> int:
    print(f"quant layer 自测 · Python {sys.version.split()[0]}")
    print("=" * 64)
    for fn in (test_expr, test_registry, test_calendar, test_quality,
               test_lookahead_guard, test_render, test_attrib,
               test_attrib_consistency):
        try:
            fn()
        except Exception as exc:  # 单个用例炸了不该吞掉其它用例的结果
            global FAIL
            FAIL += 1
            print(f"  ERROR {fn.__name__}: {exc}")
    print("=" * 64)
    print(f"通过 {PASS} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
