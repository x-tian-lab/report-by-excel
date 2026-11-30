# -*- coding: utf-8 -*-
"""行情适配层自测（不联网、不依赖真实数据）。

跑法：
    python tests/test_market_layer.py

覆盖点全是「改坏了不会报错、只会悄悄给错结论」的地方：

1. 代码归一：``600519`` / ``sh600519`` / ``600519.SH`` 必须是同一个标的；
   裸写指数代码必须报错而不是猜错市场（000001 既是上证指数也是平安银行）；
2. 幂等入库：同一天重复抓不能变成两行，重抓要能覆盖（复权价会被源站修正）；
3. 质量闸门：OHLC 逻辑错误、涨跌幅与收盘价不一致必须判 error；
   盘中未收盘的 K 线必须被标记，且不能进入收盘统计；
4. 指标口径：5 日均线 = 最近 5 个收盘价的算术平均，偏离 20 日线的符号要对；
5. **适配器等价性**：同一批数据走 CSV 和走「内存构造」算出完全一致的结论；
6. 无前视：给某一天出简报，不能用到那之后的数据。
"""

from __future__ import annotations

import sys
import tempfile
import datetime as _dt
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quant import market as MK                       # noqa: E402
from quant import market_render as MR                # noqa: E402
from quant import metrics as MT                      # noqa: E402
from quant import schema, store                       # noqa: E402
from quant.sources import Bar, Fetched, SourceError, SymbolMeta, csvfile  # noqa: E402
from quant.sources.base import normalize_symbol, parse_symbols, infer_kind  # noqa: E402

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


def _dates(n: int, start: str = "2026-01-05") -> list[str]:
    from datetime import date, timedelta
    d0 = date.fromisoformat(start)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(n)]


def _bars(symbol: str, n: int = 40, step: float = 0.5, base: float = 100.0,
          wiggle: bool = True) -> list[Bar]:
    """构造一条干净日线：每天 +step%，收盘价按 pre_close 递推，涨跌幅自洽。

    波动只掺在中间几天 —— 最后一天必须严格等于 step，否则测试断言会随「今天恰不恰好
    是波动日」而飘。
    """
    out: list[Bar] = []
    close = base
    for i, d in enumerate(_dates(n)):
        pre = close
        close = round(pre * (1 + step / 100), 4)
        if wiggle and i % 3 == 0 and 0 < i < n - 1:
            close = round(pre * (1 - step / 200), 4)      # 掺一点波动，MAD 才不为 0
        out.append(Bar(date=d, symbol=symbol, open=pre, high=max(pre, close) * 1.002,
                       low=min(pre, close) * 0.998, close=close, pre_close=pre,
                       pct_chg=round((close / pre - 1) * 100, 4),
                       volume=1000 + i, amount=(1000 + i) * close, is_final=1,
                       source="test"))
    return out


def _fetched(symbol: str, bars: list[Bar], kind: str = "stock") -> Fetched:
    return Fetched(symbol=symbol, bars=bars,
                   meta=SymbolMeta(symbol=symbol, name=f"测试{symbol[:6]}",
                                   market=symbol.split(".")[-1], kind=kind,
                                   source="test", secid="0.000000"))


def _db():
    tmp = Path(tempfile.mkdtemp()) / "mkt.db"
    return store.connect(tmp), tmp


# ---------------------------------------------------------------- 1 代码归一
def test_symbols() -> None:
    print("[sources] 代码归一")
    check("裸 6 位 → 沪市", normalize_symbol("600519") == "600519.SH")
    check("小写后缀", normalize_symbol("600519.sh") == "600519.SH")
    check("前缀写法", normalize_symbol("sz000001") == "000001.SZ")
    check("已规范", normalize_symbol("300750.SZ") == "300750.SZ")
    try:
        normalize_symbol("000001")
        check("裸写指数代码必须报错", False, "没有报错")
    except SourceError:
        check("裸写指数代码必须报错", True)
    check("去重保序", parse_symbols("600519.SH, 600519.SH,000001.SZ") ==
          ["600519.SH", "000001.SZ"])
    check("指数识别", infer_kind("000300.SH") == "index")
    check("上证指数识别", infer_kind("000001.SH") == "index")
    check("平安银行是股票而非指数", infer_kind("000001.SZ") == "stock")
    check("个股识别", infer_kind("600519.SH") == "stock")


# ---------------------------------------------------------------- 2 入库
def test_store() -> None:
    print("[store] 入库幂等与覆盖")
    conn, _ = _db()
    bars = _bars("600519.SH", n=10)
    MK.store(conn, type("R", (), {"fetched": [_fetched("600519.SH", bars)]})())
    n1 = conn.execute("SELECT COUNT(*) c FROM fact_bar").fetchone()["c"]
    MK.store(conn, type("R", (), {"fetched": [_fetched("600519.SH", bars)]})())
    n2 = conn.execute("SELECT COUNT(*) c FROM fact_bar").fetchone()["c"]
    check("重复入库不重复计数", n1 == n2 == 10, f"{n1}/{n2}")

    fixed = list(bars)
    fixed[-1] = Bar(**{**bars[-1].as_row(), "close": 999.0})
    MK.store(conn, type("R", (), {"fetched": [_fetched("600519.SH", fixed)]})())
    row = conn.execute("SELECT close FROM fact_bar WHERE symbol='600519.SH' "
                       "ORDER BY date DESC LIMIT 1").fetchone()
    check("重抓能覆盖旧值（复权修正）", row["close"] == 999.0, str(row["close"]))
    meta = conn.execute("SELECT * FROM dim_symbol").fetchone()
    check("标的维度写入了首末日期",
          meta["first_bar"] == bars[0].date and meta["last_bar"] == bars[-1].date)
    conn.close()


# ---------------------------------------------------------------- 3 质量闸门
def test_quality() -> None:
    print("[quality] 行情数据检查")
    conn, _ = _db()
    good = _bars("600519.SH", n=30)
    MK.store(conn, type("R", (), {"fetched": [_fetched("600519.SH", good)]})())
    checks = {c.check: c for c in MK.quality(conn)}
    check("干净数据无 error",
          all(c.ok for c in checks.values() if c.level == "error"))

    bad = list(good)
    last = bad[-1]
    bad[-1] = Bar(**{**last.as_row(), "high": last.close - 1})     # 最高价低于收盘
    conn2, _ = _db()
    MK.store(conn2, type("R", (), {"fetched": [_fetched("600519.SH", bad)]})())
    q2 = {c.check: c for c in MK.quality(conn2)}
    check("OHLC 逻辑错误判 error",
          (not q2["bar.ohlc_order"].ok) and q2["bar.ohlc_order"].level == "error")

    bad2 = list(good)
    bad2[-1] = Bar(**{**bad2[-1].as_row(), "pct_chg": 9.99})
    conn3, _ = _db()
    MK.store(conn3, type("R", (), {"fetched": [_fetched("600519.SH", bad2)]})())
    q3 = {c.check: c for c in MK.quality(conn3)}
    check("涨跌幅与收盘价矛盾判 error",
          (not q3["bar.pct_consistency"].ok) and q3["bar.pct_consistency"].level == "error")

    partial = list(good)
    partial[-1] = Bar(**{**partial[-1].as_row(), "is_final": 0})
    conn4, _ = _db()
    MK.store(conn4, type("R", (), {"fetched": [_fetched("600519.SH", partial)]})())
    q4 = {c.check: c for c in MK.quality(conn4)}
    check("盘中 K 线被标记", "bar.intraday" in q4 and not q4["bar.intraday"].ok)
    check("盘中 K 线不进收盘序列",
          MK.bars(conn4, "600519.SH")[-1]["date"] != partial[-1].date)
    for c in (conn, conn2, conn3, conn4):
        c.close()


# ---------------------------------------------------------------- 4 指标
def test_metrics() -> None:
    print("[metrics] 行情指标口径")
    reg = MT.load(ROOT / "quant" / "market_metrics.yaml", base_columns=MT.BAR_COLUMNS)
    ids = {m.id for m in reg}
    check("注册表加载", {"ma5", "ma20", "dev20", "vol20", "dd60", "vr5"} <= ids, str(ids))

    closes = [float(i + 1) for i in range(30)]
    env = {c: [None] * 30 for c in MT.BAR_COLUMNS}
    env["close"] = closes
    env["volume"] = [100.0] * 30
    computed = MT.compute(env, reg)
    check("ma5 = 最近 5 个收盘均值", abs(computed["ma5"][-1] - 28.0) < 1e-9,
          str(computed["ma5"][-1]))
    check("ma20 = 最近 20 个收盘均值", abs(computed["ma20"][-1] - 20.5) < 1e-9,
          str(computed["ma20"][-1]))
    check("单调上涨时偏离 20 日线为正", computed["dev20"][-1] > 0)
    check("距 60 日高 ≤ 0", computed["dd60"][-1] <= 0)
    check("量比 = 1（成交量恒定）", abs(computed["vr5"][-1] - 1.0) < 1e-9)


# ---------------------------------------------------------------- 5 简报
def test_brief() -> None:
    print("[market] 简报统计")
    conn, _ = _db()
    up = _bars("600519.SH", n=40, step=0.8)
    down = _bars("300750.SZ", n=40, step=-0.8)
    idx = _bars("000300.SH", n=40, step=0.2)
    MK.store(conn, type("R", (), {"fetched": [
        _fetched("600519.SH", up), _fetched("300750.SZ", down),
        _fetched("000300.SH", idx, kind="index")]})())
    brief = MK.build_brief(conn)
    check("标的数正确", len(brief.stats) == 3)
    check("涨跌家数", brief.advancers == 2 and brief.decliners == 1,
          f"{brief.advancers}/{brief.decliners}")
    check("指数排在个股前面", brief.stats[0].kind == "index")
    check("今日涨跌幅由收盘价重算",
          abs(brief.by_symbol("300750.SZ").pct_chg + 0.8) < 0.3,
          str(brief.by_symbol("300750.SZ").pct_chg))
    check("有结论句", bool(brief.headline) and "%" in brief.headline, brief.headline)
    check("检查项已生成", 15 <= len(brief.checks) <= 18, str(len(brief.checks)))
    conn.close()


# ---------------------------------------------------------------- 6 无前视
def test_no_lookahead() -> None:
    print("[market] 无前视")
    conn, _ = _db()
    bars = _bars("600519.SH", n=40)
    # 在未来日期注入 OHLC 脏数据与盘中 bar，验证历史简报不受未来污染也不静默写库
    bars[-1] = Bar(**{**bars[-1].as_row(), "high": bars[-1].close - 5.0, "is_final": 1})
    bars.append(Bar(**{**bars[-1].as_row(), "date": "2026-03-01", "high": bars[-1].close + 1.0,
                       "is_final": 0}))
    MK.store(conn, type("R", (), {"fetched": [_fetched("600519.SH", bars)]})())
    cut = bars[19].date

    # 构造只包含 <= cut 的独立截断库
    cut_conn, _ = _db()
    MK.store(cut_conn, type("R", (), {"fetched": [_fetched("600519.SH", bars[:20])]})())

    part = MK.build_brief(conn, cut)
    sliced = MK.build_brief(cut_conn, cut)
    full = MK.build_brief(conn)

    check("指定日期的收盘价 = 那天的收盘价",
          abs(part.by_symbol("600519.SH").close - bars[19].close) < 1e-9,
          f"{part.by_symbol('600519.SH').close} vs {bars[19].close}")
    p_s = part.by_symbol("600519.SH")
    s_s = sliced.by_symbol("600519.SH")
    check("全库 vs 截断库：均线/波动/z/裁决一致",
          p_s.ma5 == s_s.ma5 and p_s.ma20 == s_s.ma20 and p_s.z == s_s.z and p_s.verdict == s_s.verdict,
          f"full={p_s} vs sliced={s_s}")
    check("历史简报不受未来脏 OHLC 阻断", part.blocked == sliced.blocked == False,
          f"part.blocked={part.blocked}")
    check("历史简报不受未来盘中 bar 污染", part.intraday == sliced.intraday == False,
          f"part.intraday={part.intraday}")
    check("build_brief 只读不写 fact_market_check",
          conn.execute("SELECT COUNT(*) c FROM fact_market_check").fetchone()["c"] == 0)
    check("全量简报会发现末日 OHLC 错误", full.blocked is True)
    conn.close()
    cut_conn.close()


# ---------------------------------------------------------------- 7 适配器等价
def test_csv_equivalence() -> None:
    print("[adapter] CSV 与内存构造等价")
    conn, path = _db()
    bars = _bars("600519.SH", n=25) + _bars("000300.SH", n=25, step=0.1)
    MK.store(conn, type("R", (), {"fetched": [
        _fetched("600519.SH", bars[:25]), _fetched("000300.SH", bars[25:], kind="index")]})())
    direct = MK.build_brief(conn)

    csv_path = path.parent / "bars.csv"
    lines = ["date,symbol,open,high,low,close,pre_close,pct_chg,volume,amount"]
    for r in conn.execute("SELECT * FROM fact_bar ORDER BY symbol, date"):
        lines.append(",".join(str(r[k]) for k in
                              ("date", "symbol", "open", "high", "low", "close",
                               "pre_close", "pct_chg", "volume", "amount")))
    csv_path.write_text("\n".join(lines), encoding="utf-8")

    conn2, _ = _db()
    MK.store(conn2, type("R", (), {"fetched": csvfile.read(csv_path)})())
    via_csv = MK.build_brief(conn2)
    a = direct.by_symbol("600519.SH")
    b = via_csv.by_symbol("600519.SH")
    check("CSV 与库里行数一致",
          conn.execute("SELECT COUNT(*) c FROM fact_bar").fetchone()["c"] ==
          conn2.execute("SELECT COUNT(*) c FROM fact_bar").fetchone()["c"])
    check("两条路径收盘价一致", abs(a.close - b.close) < 1e-9, f"{a.close} vs {b.close}")
    check("两条路径均线一致",
          (a.ma20 is None and b.ma20 is None) or abs(a.ma20 - b.ma20) < 1e-9)
    check("两条路径结论一致", a.verdict == b.verdict, f"{a.verdict} vs {b.verdict}")
    conn.close()
    conn2.close()


# ---------------------------------------------------------------- 8 渲染
def test_render() -> None:
    print("[render] 看板与简报")
    conn, _ = _db()
    MK.store(conn, type("R", (), {"fetched": [
        _fetched("600519.SH", _bars("600519.SH", n=30)),
        _fetched("000300.SH", _bars("000300.SH", n=30, step=0.1), kind="index")]})())
    brief = MK.build_brief(conn)
    page = MR.render_html(brief)
    md = MR.render_md(brief)
    text = MR.console_summary(brief, {"html": "a.html", "md": "b.md", "json": "c.json"})
    check("看板含标题", "行情看板" in page)
    check("看板不含 Markdown 星号", "**" not in page)
    check("看板涨跌用红绿而非相反", MR.C_UP == "#dc2626" and MR.C_DOWN == "#059669")
    check("简报含表格头", "| 标的 | 代码 | 收盘 |" in md)
    check("终端摘要不超过 30 行", len(text.splitlines()) <= 30, str(len(text.splitlines())))
    check("终端给出下一步路径", "看板" in text and "a.html" in text)
    conn.close()


# ------------------------------------------------- 7.5 当天 K 线不能冒充收盘价
def test_csv_intraday_mark() -> None:
    """腾讯的接口盘中就会返回当天那根，新浪要等第二天。

    CSV 源如果把当天那根标成「已收盘」，「今日涨跌」就会变成一个随时在变的
    临时值 —— 同一份报告早晚各跑一次结论不一样，而且没有任何报错。
    """
    print("[adapter] CSV 里的当天 K 线不能被当成已收盘")
    from quant.sources.base import bar_is_final

    today = _dt.date.today().isoformat()
    tmp = Path(tempfile.mkdtemp())
    csv_path = tmp / "600519.SH.csv"
    csv_path.write_text(
        "date,open,high,low,close,volume,amount\n"
        "2026-01-05,10,11,9,10.5,1000,10000\n"
        f"{today},12,13,11,12.5,2000,20000\n",
        encoding="utf-8")

    f = csvfile.read(csv_path)[0]
    by_date = {b.date: b for b in f.bars}
    check("历史行标为已收盘", by_date["2026-01-05"].is_final == 1)
    # 当天这根只能跟当前时刻一致：盘中是 0、收盘后是 1。
    # 不能写死 0，否则这份测试在收盘后就自己失败了。
    check("当天行跟随收盘时刻", by_date[today].is_final == bar_is_final(today),
          f"is_final={by_date[today].is_final}")

    noon = _dt.datetime.combine(_dt.date.today(), _dt.time(9, 30))
    after = _dt.datetime.combine(_dt.date.today(), _dt.time(15, 30))
    check("开盘时当天算未收盘", bar_is_final(today, noon) == 0)
    check("15:05 后当天算收盘", bar_is_final(today, after) == 1)
    check("历史日期永远算收盘", bar_is_final("2020-01-02", noon) == 1)


def main() -> int:
    print(f"market layer 自测 · Python {sys.version.split()[0]}")
    print("=" * 64)
    for fn in (test_symbols, test_store, test_quality, test_metrics,
               test_brief, test_no_lookahead, test_csv_equivalence,
               test_csv_intraday_mark, test_render):
        try:
            fn()
        except Exception as exc:      # 单个用例炸了不该吞掉其它用例
            global FAIL
            FAIL += 1
            print(f"  ERROR {fn.__name__}: {exc}")
    print("=" * 64)
    print(f"通过 {PASS} / 失败 {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
