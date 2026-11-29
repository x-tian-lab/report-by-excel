# -*- coding: utf-8 -*-
"""行情侧：入库 → 质量闸门 → 分析。

和质检侧共用一套骨架（维度 + 事实 + 审计 + 指标注册表 + 稳健 z），
但有三条行情专属的规矩，写错就会得出「假结论」：

1. **盘中那根 K 线不是收盘价。** ``is_final=0`` 的 bar 只用来提示「现在是盘中」，
   所有统计一律截止到最后一个已收盘交易日。否则上午十点和下午三点跑出来的
   「今日涨跌」不一样，报告就没人信了。
2. **交易日历来自数据本身。** 不猜节假日：某一天「至少一半标的都有 K 线」就算交易日。
   单只标的在这天没数据 = 停牌，是 warn 不是 error —— 停牌不等于数据坏了。
3. **涨跌幅优先用收盘价重算。** 源站给的 ``pct_chg`` 只用来对账，两边差超过 0.3pp
   就报错，因为那意味着复权或除权处理有问题，后面的均线和波动率全都不可信。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import measures as M
from . import metrics as MT

MIN_BARS = 25            # 少于 25 个交易日，20 日均线还没成型
HIST_FOR_Z = 60          # 稳健 z 的历史窗口
Z_ALERT = 2.0
Z_LEAN = 1.2
VOL_RATIO_ALERT = 1.5
PCT_TOLERANCE = 0.3      # 源站涨跌幅 vs 重算值，容忍 0.3pp（复权四舍五入）


# ------------------------------------------------------------------ 入库
def store(conn: sqlite3.Connection, report) -> dict:
    """把一次取数的结果写进 ``fact_bar``。按 (date, symbol) upsert，重跑幂等。"""
    stamp = datetime.now().isoformat(timespec="seconds")
    rows: list[dict] = []
    for item in report.fetched:
        for bar in item.bars:
            row = bar.as_row()
            row["fetched_at"] = stamp
            rows.append(row)

    conn.executemany(
        """INSERT INTO fact_bar(date, symbol, open, high, low, close, pre_close, pct_chg,
              volume, amount, is_final, source, fetched_at)
           VALUES(:date,:symbol,:open,:high,:low,:close,:pre_close,:pct_chg,
              :volume,:amount,:is_final,:source,:fetched_at)
           ON CONFLICT(date, symbol) DO UPDATE SET
             open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
             pre_close=excluded.pre_close, pct_chg=excluded.pct_chg,
             volume=excluded.volume, amount=excluded.amount,
             is_final=excluded.is_final, source=excluded.source,
             fetched_at=excluded.fetched_at""",
        rows,
    )

    for item in report.fetched:
        meta = item.meta
        span = conn.execute(
            "SELECT MIN(date) a, MAX(date) b FROM fact_bar WHERE symbol=?", (item.symbol,)
        ).fetchone()
        conn.execute(
            """INSERT INTO dim_symbol(symbol, name, market, kind, source, secid,
                  first_bar, last_bar, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(symbol) DO UPDATE SET
                 name=COALESCE(NULLIF(excluded.name,''), dim_symbol.name),
                 market=excluded.market, kind=excluded.kind, source=excluded.source,
                 secid=COALESCE(NULLIF(excluded.secid,''), dim_symbol.secid),
                 first_bar=excluded.first_bar, last_bar=excluded.last_bar,
                 updated_at=excluded.updated_at""",
            (item.symbol, meta.name if meta else "", meta.market if meta else "",
             meta.kind if meta else "", meta.source if meta else "",
             meta.secid if meta else "", span["a"], span["b"], stamp),
        )
    conn.commit()
    return {"bars": len(rows), "symbols": len(report.fetched), "at": stamp}


# ------------------------------------------------------------------ 查询
def symbols(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM dim_symbol ORDER BY kind DESC, symbol"
    ).fetchall()


def dates(conn: sqlite3.Connection) -> list[str]:
    return [r["date"] for r in conn.execute(
        "SELECT DISTINCT date FROM fact_bar ORDER BY date")]


def last_final_date(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT MAX(date) d FROM fact_bar WHERE is_final=1").fetchone()
    return row["d"] if row and row["d"] else None


def bars(conn: sqlite3.Connection, symbol: str, until: str | None = None,
         only_final: bool = True, limit: int | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM fact_bar WHERE symbol=?"
    args: list = [symbol]
    if only_final:
        sql += " AND is_final=1"
    if until:
        sql += " AND date<=?"
        args.append(until)
    sql += " ORDER BY date"
    rows = conn.execute(sql, args).fetchall()
    return rows[-limit:] if limit else rows


# ------------------------------------------------------------------ 质量闸门
@dataclass
class Check:
    check: str
    level: str          # error / warn
    ok: bool
    detail: str
    symbol: str = ""

    @property
    def label(self) -> str:
        return CHECK_LABELS.get(self.check, self.check)


CHECK_LABELS = {
    "bar.ohlc_order": "OHLC 逻辑自洽（高≥开收、低≤开收）",
    "bar.pct_consistency": "涨跌幅与收盘价对得上",
    "bar.volume_positive": "成交量非零",
    "bar.calendar_gap": "交易日无缺口（缺=停牌）",
    "bar.stale": "最新一根 K 线不落后",
    "bar.intraday": "末根 K 线已收盘",
}


def _market_dates(conn: sqlite3.Connection, until: str | None = None) -> list[str]:
    """交易日历：当天至少一半标的有 K 线就算交易日。不猜节假日。"""
    if until:
        rows = conn.execute(
            """SELECT date, COUNT(*) n FROM fact_bar
               WHERE is_final=1 AND date<=? GROUP BY date ORDER BY date""",
            (until,),
        ).fetchall()
        total = conn.execute(
            "SELECT COUNT(DISTINCT symbol) c FROM fact_bar WHERE date<=?", (until,)
        ).fetchone()["c"] or 1
    else:
        rows = conn.execute(
            """SELECT date, COUNT(*) n FROM fact_bar
               WHERE is_final=1 GROUP BY date ORDER BY date"""
        ).fetchall()
        total = conn.execute("SELECT COUNT(DISTINCT symbol) c FROM fact_bar").fetchone()["c"] or 1
    if not rows:
        return []
    return [r["date"] for r in rows if r["n"] * 2 >= total]


def quality(conn: sqlite3.Connection, until: str | None = None,
            persist: bool = True) -> list[Check]:
    """逐标的检查，按「标的 × 检查项」聚合，避免几百条同样的问题刷屏。

    ``until`` 限定检查截止日（防前视偏差）；``persist=False`` 用于只读报告避免静默写库。
    """
    checks: list[Check] = []
    calendar = _market_dates(conn, until=until)
    last_day = calendar[-1] if calendar else None

    for meta in symbols(conn):
        sym = meta["symbol"]
        rows = bars(conn, sym, until=until)
        if not rows:
            checks.append(Check("bar.stale", "warn", False, "库里没有已收盘 K 线", sym))
            continue

        bad_ohlc = [r["date"] for r in rows
                    if not (r["high"] >= max(r["open"], r["close"], r["low"])
                            and r["low"] <= min(r["open"], r["close"], r["high"])
                            and min(r["open"], r["high"], r["low"], r["close"]) > 0)]
        checks.append(Check("bar.ohlc_order", "error", not bad_ohlc,
                            "全部自洽" if not bad_ohlc else
                            f"{len(bad_ohlc)} 根不自洽，如 {bad_ohlc[0]}", sym))

        mism = []
        for r in rows:
            if not r["pre_close"] or r["pct_chg"] is None:
                continue
            recomputed = (r["close"] / r["pre_close"] - 1) * 100
            if abs(recomputed - r["pct_chg"]) > PCT_TOLERANCE:
                mism.append(r["date"])
        checks.append(Check("bar.pct_consistency", "error", not mism,
                            "全部一致" if not mism else
                            f"{len(mism)} 根偏差超 {PCT_TOLERANCE}pp，如 {mism[0]}（复权或除权处理可疑）",
                            sym))

        zero_vol = [r["date"] for r in rows if not r["volume"]]
        checks.append(Check("bar.volume_positive", "warn", not zero_vol,
                            "全部有成交" if not zero_vol else
                            f"{len(zero_vol)} 天零成交，如 {zero_vol[0]}", sym))

        row_dates = {r["date"] for r in rows}
        missing = [d for d in calendar if d not in row_dates]
        checks.append(Check("bar.calendar_gap", "warn", not missing,
                            "无缺口" if not missing else
                            f"缺 {len(missing)} 个交易日（停牌？）：{', '.join(missing[:3])}", sym))

        gap_days = (datetime.fromisoformat(last_day).date()
                    - datetime.fromisoformat(rows[-1]["date"]).date()).days if last_day else 0
        # 只有「落后」才算问题。超前（今天的指数已经入库、个股还没）不是错，
        # 之前这里用 == 判断，会报出「落后市场 -1 天」这种自相矛盾的话。
        if gap_days > 0:
            stale_ok, stale_detail = False, f"最新一根是 {rows[-1]['date']}，落后市场 {gap_days} 天"
        elif gap_days < 0:
            stale_ok, stale_detail = True, f"最新一根是 {rows[-1]['date']}，比市场日历还新"
        else:
            stale_ok, stale_detail = True, "与市场最新日一致"
        checks.append(Check("bar.stale", "warn", stale_ok, stale_detail, sym))

        if until:
            partial = conn.execute(
                "SELECT date FROM fact_bar WHERE symbol=? AND is_final=0 AND date<=? "
                "ORDER BY date DESC LIMIT 1", (sym, until)).fetchone()
        else:
            partial = conn.execute(
                "SELECT date FROM fact_bar WHERE symbol=? AND is_final=0 "
                "ORDER BY date DESC LIMIT 1", (sym,)).fetchone()
        if partial:
            checks.append(Check("bar.intraday", "warn", False,
                                f"{partial['date']} 那根还在盘中，未计入收盘统计", sym))

    if persist:
        _persist(conn, checks, day=until or last_final_date(conn) or "")
    return checks


def _persist(conn: sqlite3.Connection, checks: list[Check], day: str | None = None) -> None:
    """只留「没通过」的检查，作为审计痕迹；通过的项不入库，免得表无限膨胀。"""
    day = day if day is not None else (last_final_date(conn) or "")
    conn.execute("DELETE FROM fact_market_check WHERE date=?", (day,))
    conn.executemany(
        """INSERT OR REPLACE INTO fact_market_check(date, symbol, check_name, level, ok, detail)
           VALUES(?,?,?,?,?,?)""",
        [(day, c.symbol, c.check, c.level, 1 if c.ok else 0, c.detail)
         for c in checks if not c.ok],
    )
    conn.commit()


# ------------------------------------------------------------------ 分析
@dataclass
class SymbolStat:
    symbol: str
    name: str = ""
    kind: str = "stock"
    date: str = ""
    close: float = 0.0
    pct_chg: float = 0.0        # 百分数
    n_bars: int = 0
    ma5: float | None = None
    ma20: float | None = None
    dev20: float | None = None      # 小数
    ret5: float | None = None
    ret20: float | None = None
    vol20: float | None = None
    dd60: float | None = None
    vr5: float | None = None
    z: float | None = None
    verdict: str = "样本少"
    note: str = ""
    spark: list[float] = field(default_factory=list)
    spark_dates: list[str] = field(default_factory=list)


@dataclass
class MarketBrief:
    date: str = ""
    intraday: bool = False
    intraday_at: str = ""
    stats: list[SymbolStat] = field(default_factory=list)
    advancers: int = 0
    decliners: int = 0
    flats: int = 0
    median_pct: float = 0.0
    best: SymbolStat | None = None
    worst: SymbolStat | None = None
    checks: list[Check] = field(default_factory=list)
    headline: str = ""
    sub: str = ""
    level: str = "mute"

    @property
    def errors(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.level == "error"]

    @property
    def warns(self) -> list[Check]:
        return [c for c in self.checks if not c.ok and c.level == "warn"]

    @property
    def blocked(self) -> bool:
        return bool(self.errors)

    def by_symbol(self, symbol: str) -> SymbolStat | None:
        return next((s for s in self.stats if s.symbol == symbol), None)


def _verdict(stat: SymbolStat) -> tuple[str, str]:
    if stat.n_bars < MIN_BARS:
        return "样本少", f"只有 {stat.n_bars} 个交易日，20 日线还没成型"
    if stat.z is None:
        return "正常波动", "历史波动过小，z 分数没有意义"
    z = stat.z
    heavy = "放量" if (stat.vr5 or 0) >= VOL_RATIO_ALERT else ""
    if z >= Z_ALERT:
        return "异动上涨", f"涨跌幅是近 {HIST_FOR_Z} 日中位数的 {z:.1f} 个稳健标准差，{heavy or '未见放量'}"
    if z <= -Z_ALERT:
        return "异动下跌", f"跌得比近 {HIST_FOR_Z} 日都急（{z:.1f} 个稳健标准差），{heavy or '未见放量'}"
    if z >= Z_LEAN:
        return "偏强", "高于常态但没到异动"
    if z <= -Z_LEAN:
        return "偏弱", "低于常态但没到异动"
    return "正常波动", ""


def _default_as_of(conn: sqlite3.Connection) -> str | None:
    """默认报告日：**大多数标的都有数据**的最后一天。

    不能直接取 ``MAX(date)``。实测：腾讯的指数当天就有 K 线，个股要晚一些，
    直接取 MAX 会得到「指数今天、个股昨天」的混排 —— 标题写 11-25，
    个股那几列其实还是 11-24 的涨跌，涨跌家数也跟着错，而且一句提示都没有。
    所以这里用与质量闸门**同一个**交易日历（当天至少一半标的有数据）。
    """
    cal = _market_dates(conn)
    if cal:
        return cal[-1]
    return last_final_date(conn)


def build_brief(conn: sqlite3.Connection, date: str | None = None,
                registry: list | None = None) -> MarketBrief:
    """出某一交易日的行情简报。默认用最后一个**已收盘**交易日。"""
    as_of = date or _default_as_of(conn)
    if not as_of:
        raise ValueError("库里没有已收盘的行情，先跑 `python -m quant market fetch`")

    reg = registry if registry is not None else MT.load(
        _metrics_path(), base_columns=MT.BAR_COLUMNS)
    brief = MarketBrief(date=as_of)

    if date:
        partial = conn.execute(
            "SELECT date FROM fact_bar WHERE is_final=0 AND date<=? ORDER BY date DESC LIMIT 1",
            (as_of,),
        ).fetchone()
    else:
        partial = conn.execute(
            "SELECT date FROM fact_bar WHERE is_final=0 ORDER BY date DESC LIMIT 1"
        ).fetchone()
    if partial:
        brief.intraday = True
        brief.intraday_at = partial["date"]

    for meta in symbols(conn):
        rows = bars(conn, meta["symbol"], until=as_of)
        if not rows:
            continue
        stat = SymbolStat(symbol=meta["symbol"], name=meta["name"] or "",
                          kind=meta["kind"] or "stock", n_bars=len(rows))
        last = rows[-1]
        stat.date = last["date"]
        stat.close = float(last["close"])
        prev = rows[-2]["close"] if len(rows) > 1 else last["pre_close"]
        stat.pct_chg = ((stat.close / prev - 1) * 100) if prev else float(last["pct_chg"] or 0.0)
        tail = rows[-60:]
        stat.spark = [float(r["close"]) for r in tail]
        stat.spark_dates = [r["date"] for r in tail]

        if reg:
            env = {c: [(float(r[c]) if r[c] is not None else None) for r in rows]
                   for c in MT.BAR_COLUMNS}
            computed = MT.compute(env, reg)
            def last_of(mid):
                series = computed.get(mid) or []
                return series[-1] if series else None
            stat.ma5 = last_of("ma5")
            stat.ma20 = last_of("ma20")
            stat.dev20 = last_of("dev20")
            stat.ret5 = last_of("ret5")
            stat.ret20 = last_of("ret20")
            stat.vol20 = last_of("vol20")
            stat.dd60 = last_of("dd60")
            stat.vr5 = last_of("vr5")

        # 排除当日涨跌幅本身，避免单日极端波动自污染历史分布
        history = [((rows[i]["close"] / rows[i - 1]["close"] - 1) * 100)
                   for i in range(1, len(rows) - 1)
                   if rows[i - 1]["close"]]
        stat.z = M.robust_z(stat.pct_chg, history[-HIST_FOR_Z:])
        stat.verdict, stat.note = _verdict(stat)
        if stat.date != as_of:
            # 数据停在更早一天：不标出来，读者会把旧涨跌当成今天
            stat.verdict = "数据滞后"
            stat.note = f"最后一根是 {stat.date}，比报告日 {as_of} 落后，未计入涨跌家数"
        brief.stats.append(stat)

    if not brief.stats:
        raise ValueError(f"{as_of} 没有任何标的的数据")

    # 涨跌家数、中位数、最强最弱只算「数据对齐到报告日」的标的
    live = [s for s in brief.stats if s.date == as_of] or brief.stats
    pcts = [s.pct_chg for s in live]
    brief.advancers = sum(1 for p in pcts if p > 0.05)
    brief.decliners = sum(1 for p in pcts if p < -0.05)
    brief.flats = len(pcts) - brief.advancers - brief.decliners
    brief.median_pct = M.median_mad(pcts)[0] if pcts else 0.0
    brief.best = max(live, key=lambda s: s.pct_chg)
    brief.worst = min(live, key=lambda s: s.pct_chg)
    # 指数在前（先看环境），个股按当日涨跌排（先看异动）
    brief.stats.sort(key=lambda s: (s.kind != "index", -s.pct_chg if s.kind != "index" else 0,
                                    s.symbol))
    brief.checks = quality(conn, until=as_of, persist=False)
    brief.headline, brief.sub, brief.level = _plain(brief)
    return brief


def _metrics_path() -> Path:
    return Path(__file__).resolve().parent / "market_metrics.yaml"


def _plain(brief: MarketBrief) -> tuple[str, str, str]:
    """一句话结论。行情版的「今天行不行」= 涨跌家数 + 中位涨跌 + 大盘。"""
    n = len(brief.stats)
    head = (f"今天 {n} 个标的 {brief.advancers} 涨 {brief.decliners} 跌"
            f"{'，' + str(brief.flats) + ' 平' if brief.flats else ''}，"
            f"中位 {brief.median_pct:+.2f}%")

    index = brief.by_symbol("000300.SH") or brief.by_symbol("000001.SH")
    env = ""
    if index:
        default_name = "沪深300" if index.symbol == "000300.SH" else (
            "上证指数" if index.symbol == "000001.SH" else index.symbol
        )
        idx_name = index.name or default_name
        if index.pct_chg <= -1:
            env = f"{idx_name} {index.pct_chg:+.2f}%，大盘走弱"
        elif index.pct_chg >= 1:
            env = f"{idx_name} {index.pct_chg:+.2f}%，大盘走强"
        else:
            env = f"{idx_name} {index.pct_chg:+.2f}%，大盘震荡"

    parts = []
    # 只有「真涨/真跌」才值得点名；全都小涨小跌时点名最弱会误导
    if brief.best and brief.best.pct_chg > 0.5:
        parts.append(f"最强 {brief.best.name or brief.best.symbol}（{brief.best.pct_chg:+.2f}%）")
    if brief.worst and brief.worst.pct_chg < -0.5:
        parts.append(f"最弱 {brief.worst.name or brief.worst.symbol}（{brief.worst.pct_chg:+.2f}%）")
    sub = "；".join([p for p in [env] if p] + parts)

    if brief.blocked:
        return "行情数据有问题，今天这版不能用", "质量闸门有 error，先查数据", "bad"
    if brief.median_pct <= -0.8:
        return head, sub, "bad"
    if brief.median_pct >= 0.8:
        return head, sub, "ok"
    return head, sub, "mute"
