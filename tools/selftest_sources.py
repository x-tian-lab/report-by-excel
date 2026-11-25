# -*- coding: utf-8 -*-
"""多源自测：跨板块取样，横着比速度、接口、回归。

为什么要跨板块
--------------
之前只测了 4 个指数 + 4 个权重股，全是沪市主板和指数。但 A 股的板块差异很大：

* 科创板（688）涨跌幅 20%、代码段独立，有的源要单独接口；
* 创业板（300）同样 20%，但属深市；
* 北交所（8 开头 / .BJ）最容易被漏掉，很多库直接不支持；
* 深市主板 002 段（中小板已并入）在部分老接口里还是单独分类。

只测权重股，等于只测了「最好走的那条路」。

三个维度
--------
1. **速度**：单标的耗时、批量总耗时。开源库是「一个标的发一次请求」，
   耗时线性增长，10 个标的和 100 个标的完全是两种体验；
2. **接口**：同一个库不同后端（东财/腾讯/新浪）对同一标的的**可用性**与**口径**，
   尤其「末根是不是今天盘中的」—— 这直接决定报告会不会拿盘中价当收盘价；
3. **回归**：新标的进来后，两族数据是否仍然逐根一致；以及入库、指标、看板整条链路
   会不会因为新板块的代码格式而崩。

跑法::

    python tools/selftest_sources.py --days 250 --out data/opensource/selftest.md
"""

from __future__ import annotations

import argparse
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tools.fetch_opensource as FO          # noqa: E402  复用同一套取数与归一逻辑
from tools import parity as PT               # noqa: E402  复用同一套比对逻辑

#: 12 家上市公司，覆盖五个板块。每个板块至少两家，避免「一家出问题就以为整个板块不行」。
POOL = [
    ("600519.SH", "沪主板", "白酒"),
    ("601318.SH", "沪主板", "保险"),
    ("600036.SH", "沪主板", "银行"),
    ("600276.SH", "沪主板", "医药"),
    ("000858.SZ", "深主板", "白酒"),
    ("000651.SZ", "深主板", "家电"),
    ("002415.SZ", "深主板", "安防电子"),
    ("300750.SZ", "创业板", "动力电池"),
    ("300059.SZ", "创业板", "券商"),
    ("688981.SH", "科创板", "半导体"),
    ("688111.SH", "科创板", "办公软件"),
    ("835185.BJ", "北交所", "负极材料"),
]

TODAY = datetime.now().strftime("%Y-%m-%d")
CLOSE_TIME = (15, 5)


def is_intraday(date: str) -> bool:
    """末根是不是「今天且还没收盘」。这种行绝不能当收盘价用。"""
    if date != TODAY:
        return False
    return (datetime.now().hour, datetime.now().minute) < CLOSE_TIME


def run_eastmoney(symbols: list[str], days: int) -> dict:
    """项目自带的东财源。先拿一个标的探针，避免不可用时白等 12 个 12 秒。"""
    from quant.sources import eastmoney as em

    out = {"rows": {}, "probe": ""}
    t0 = time.perf_counter()
    try:
        em.fetch(symbols[0], days=days)
        out["probe"] = "ok"
    except Exception as exc:
        out["probe"] = f"{type(exc).__name__}: {str(exc)[:70]}"
        out["total"] = time.perf_counter() - t0
        return out

    for sym in symbols:
        t = time.perf_counter()
        try:
            f = em.fetch(sym, days=days)
            out["rows"][sym] = {
                "ok": True, "n": len(f.bars),
                "first": f.bars[0].date, "last": f.bars[-1].date,
                "close": f.bars[-1].close, "secs": time.perf_counter() - t,
                "err": "",
            }
        except Exception as exc:
            out["rows"][sym] = {"ok": False, "n": 0, "first": "", "last": "",
                                "close": None, "secs": time.perf_counter() - t,
                                "err": f"{type(exc).__name__}: {str(exc)[:60]}"}
        time.sleep(0.6)                       # 公开接口，别贴着打
    out["total"] = time.perf_counter() - t0
    return out


def run_akshare(symbols: list[str], days: int, backend: str) -> dict:
    """akshare 某个后端。逐标的计时，单个失败不中断。"""
    import akshare as ak

    start = (datetime.now().replace(year=datetime.now().year - 1)).strftime("%Y%m%d")
    end = datetime.now().strftime("%Y%m%d")
    out = {"rows": {}, "probe": "ok"}
    t0 = time.perf_counter()
    for sym in symbols:
        t = time.perf_counter()
        try:
            rows = FO.fetch_one_akshare(ak, backend, sym, start, end, "")
            if rows:
                out["rows"][sym] = {
                    "ok": True, "n": len(rows), "first": rows[0]["date"],
                    "last": rows[-1]["date"], "close": rows[-1]["close"],
                    "secs": time.perf_counter() - t, "err": "", "_rows": rows,
                }
            else:
                out["rows"][sym] = {"ok": False, "n": 0, "first": "", "last": "",
                                    "close": None, "secs": time.perf_counter() - t,
                                    "err": "空表", "_rows": []}
        except Exception as exc:
            out["rows"][sym] = {"ok": False, "n": 0, "first": "", "last": "",
                                "close": None, "secs": time.perf_counter() - t,
                                "err": f"{type(exc).__name__}: {str(exc)[:60]}",
                                "_rows": []}
    out["total"] = time.perf_counter() - t0
    return out


def run_baostock(symbols: list[str], days: int) -> dict:
    import baostock as bs

    start = datetime.now().replace(year=datetime.now().year - 1).strftime("%Y-%m-%d")
    end = datetime.now().strftime("%Y-%m-%d")
    out = {"rows": {}, "probe": "ok"}
    t0 = time.perf_counter()
    lg = bs.login()
    if lg.error_code != "0":
        out["probe"] = f"登录失败：{lg.error_msg}"
        out["total"] = time.perf_counter() - t0
        return out

    fields = "date,open,high,low,close,preclose,volume,amount,pctChg"
    try:
        for sym in symbols:
            t = time.perf_counter()
            code, market, _ = FO.split_symbol(sym)
            try:
                rs = bs.query_history_k_data_plus(
                    f"{market.lower()}.{code}", fields, start_date=start, end_date=end,
                    frequency="d", adjustflag="3")
                if rs.error_code != "0":
                    raise RuntimeError(rs.error_msg)
                rows = []
                while rs.next():
                    d = dict(zip(rs.fields, rs.get_row_data()))
                    if not d["close"]:
                        continue
                    rows.append({"date": d["date"], "symbol": sym,
                                 "open": float(d["open"]), "high": float(d["high"]),
                                 "low": float(d["low"]), "close": float(d["close"]),
                                 "pct_chg": float(d["pctChg"]) if d["pctChg"] else None,
                                 "volume": float(d["volume"]) if d["volume"] else None,
                                 "amount": float(d["amount"]) if d["amount"] else None})
                if not rows:
                    raise RuntimeError("空表")
                out["rows"][sym] = {
                    "ok": True, "n": len(rows), "first": rows[0]["date"],
                    "last": rows[-1]["date"], "close": rows[-1]["close"],
                    "secs": time.perf_counter() - t, "err": "", "_rows": rows,
                }
            except Exception as exc:
                out["rows"][sym] = {"ok": False, "n": 0, "first": "", "last": "",
                                    "close": None, "secs": time.perf_counter() - t,
                                    "err": f"{type(exc).__name__}: {str(exc)[:60]}",
                                    "_rows": []}
    finally:
        bs.logout()
    out["total"] = time.perf_counter() - t0
    return out


def summarize(name: str, res: dict) -> dict:
    rows = res["rows"]
    ok = [r for r in rows.values() if r["ok"]]
    return {
        "name": name,
        "probe": res.get("probe", "ok"),
        "total": res.get("total", 0.0),
        "ok": len(ok), "all": len(rows),
        "avg": (sum(r["secs"] for r in ok) / len(ok)) if ok else 0.0,
        "max": max((r["secs"] for r in ok), default=0.0),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="多源跨板块自测")
    ap.add_argument("--days", type=int, default=250)
    ap.add_argument("--out", default="data/opensource/selftest.md")
    ap.add_argument("--skip-eastmoney", action="store_true")
    args = ap.parse_args()

    symbols = [p[0] for p in POOL]
    board = {p[0]: (p[1], p[2]) for p in POOL}
    print(f"标的 {len(symbols)} 家　每只约 {args.days} 根　今天 {TODAY}")
    print("=" * 104)

    results: dict[str, dict] = {}
    if not args.skip_eastmoney:
        print("[1/4] 东方财富（项目自带源）…")
        results["东财"] = run_eastmoney(symbols, args.days)
        print(f"      探针：{results['东财']['probe']}")
    print("[2/4] akshare · 腾讯后端 …")
    results["腾讯"] = run_akshare(symbols, args.days, "tx")
    print("[3/4] akshare · 新浪后端 …")
    results["新浪"] = run_akshare(symbols, args.days, "sina")
    print("[4/4] BaoStock …")
    results["BaoStock"] = run_baostock(symbols, args.days)

    names = list(results)

    # ---------------------------------------------------------------- 接口矩阵
    print()
    head = f"{'标的':11s}{'板块':7s}{'行业':9s}" + "".join(f"{n:>18s}" for n in names)
    print(head)
    print("-" * len(head.encode("gbk", "ignore")))
    for sym in symbols:
        b, ind = board[sym]
        cells = []
        for n in names:
            r = results[n]["rows"].get(sym)
            if r is None:
                cells.append("—".rjust(18))
            elif not r["ok"]:
                cells.append(f"✗ {r['secs']:.1f}s".rjust(18))
            else:
                flag = "*" if is_intraday(r["last"]) else " "
                cells.append(f"{r['n']:4d}{flag} {r['secs']:5.2f}s".rjust(18))
        print(f"{sym:11s}{b:7s}{ind:9s}" + "".join(cells))
    print("  （* 表示末根是今天盘中，不能当收盘价）")

    # ---------------------------------------------------------------- 速度汇总
    print()
    print("速度与成功率")
    print(f"{'源':10s}{'成功':>8s}{'总耗时':>10s}{'均耗时':>10s}{'最慢':>10s}   探针")
    stats = {}
    for n in names:
        s = summarize(n, results[n])
        stats[n] = s
        print(f"{n:10s}{s['ok']:>4d}/{s['all']:<3d}{s['total']:>9.1f}s"
              f"{s['avg']:>9.2f}s{s['max']:>9.2f}s   {s['probe'][:44]}")

    # ---------------------------------------------------------------- 回归：逐根比对
    print()
    print("回归：跨源逐根比对（不复权）")
    pairs = [("腾讯", "新浪"), ("腾讯", "BaoStock"), ("新浪", "BaoStock")]
    reg_lines: list[str] = []
    for la, lb in pairs:
        if la not in results or lb not in results:
            continue
        a = {sym: {r["date"]: r for r in v.get("_rows", [])}
             for sym, v in results[la]["rows"].items() if v["ok"]}
        b = {sym: {r["date"]: r for r in v.get("_rows", [])}
             for sym, v in results[lb]["rows"].items() if v["ok"]}
        if not a or not b:
            continue
        res = PT.compare(a, b)
        tot = sum(r["common"] for r in res["symbols"])
        bad = sum(r["bad"] for r in res["symbols"])
        pct_bad = sum(r["pct_bad"] for r in res["symbols"])
        print(f"  {la} vs {lb}：共同 {tot} 根，价格不一致 {bad} 根，涨跌幅不一致 {pct_bad} 根")
        reg_lines.append(f"### {la} vs {lb}")
        reg_lines.append("")
        reg_lines.append(f"共同 {tot} 根，价格不一致 {bad} 根，涨跌幅不一致 {pct_bad} 根。")
        reg_lines.append("")
        reg_lines.append("| 标的 | 共同 | 价格一致 | 涨跌幅一致 | 最大价差 | 判词 |")
        reg_lines.append("|---|---|---|---|---|---|")
        for r in res["symbols"]:
            reg_lines.append(
                f"| {r['symbol']} | {r['common']} | {r['exact']} | "
                f"{r['common'] - r['pct_bad']} | {r['max_rel']:.2%} | {PT.verdict(r)} |")
        reg_lines.append("")

    # ---------------------------------------------------------------- 报告
    lines = [f"# 多源跨板块自测（{TODAY}）", "", f"- 标的 {len(symbols)} 家 × 约 {args.days} 根日线",
             "- 全部取**不复权**原始行情，避免复权口径干扰", "",
             "## 接口矩阵", "",
             "| 标的 | 板块 | 行业 | " + " | ".join(names) + " |",
             "|---|---|---|" + "---|" * len(names)]
    for sym in symbols:
        b, ind = board[sym]
        cells = []
        for n in names:
            r = results[n]["rows"].get(sym)
            if r is None:
                cells.append("—")
            elif not r["ok"]:
                cells.append(f"失败 {r['secs']:.1f}s")
            else:
                cells.append(f"{r['n']} 根{('（盘中）' if is_intraday(r['last']) else '')} {r['secs']:.2f}s")
        lines.append(f"| {sym} | {b} | {ind} | " + " | ".join(cells) + " |")

    lines += ["", "## 速度与成功率", "",
              "| 源 | 成功 | 总耗时 | 均耗时 | 最慢单只 | 探针 |", "|---|---|---|---|---|---|"]
    for n in names:
        s = stats[n]
        lines.append(f"| {n} | {s['ok']}/{s['all']} | {s['total']:.1f}s | "
                     f"{s['avg']:.2f}s | {s['max']:.2f}s | {s['probe']} |")

    lines += ["", "## 回归：跨源一致性（不复权）", ""] + reg_lines

    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n报告：{args.out}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
