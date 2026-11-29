# -*- coding: utf-8 -*-
"""多源行情一致性比对：把两份统一 CSV 逐根对齐，找出「同一根 K 线两边不一样」。

为什么值得单独写一个工具
------------------------
接一个新数据源，最危险的不是取不到数，而是**取到了、看着正常、但和原来那套不一样**。
这些差异不会抛异常，只会让「偏离 20 日线」从 +1.6% 变成 -3.2%，
然后你拿着翻转后的结论去做决策。

所以先把基准立起来：**不比对，不许换源**。

判词为什么盯着涨跌幅（``pct_chg``）而不是收盘价
------------------------------------------------
这是这个工具最关键的一个设计。收盘价差异有两种完全不同的来源：

1. **复权口径不同** —— 前复权以「哪天为基准」各源不一样，同一根 K 线的复权价
   可以差 1~2%，但**涨跌幅是完全一致的**（复权因子在相邻交易日相除约掉了）。
   这种差异不影响「今天涨了没、偏离均线多少」之外的历史绝对价位，可接受，
   只要别把两个源的复权价混在一条序列里。
2. **原始数据不同** —— 成交价、成交量本身就不同。这种必须先查清楚再用。

光看收盘价这两种分不开，一看涨跌幅就分开了。所以判词逻辑是：

* 涨跌幅有不一致 → 「原始数据不同」，红牌；
* 涨跌幅全一致、收盘价不一致 → 「复权口径差异」，黄牌，可解释；
* 都一致 → 绿牌，可以换源。

量能单独比**成交额**（元，与复权无关，也不受「手/股」单位影响）：
中位数比值偏离 1.0 就是单位错了，一眼能看出来。

用法::

    python tools/parity.py --a data/opensource/eastmoney_raw.csv ^
                           --b data/opensource/baostock_qfq.csv ^
                           --label-a 东方财富 --label-b BaoStock ^
                           --out data/opensource/parity_baostock.md
"""

from __future__ import annotations

import argparse
import csv
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

PRICE_FIELDS = ("open", "high", "low", "close")
TOL_CENT = 0.005        # 绝对容差：一分钱以内算「小数位差异」
TOL_REL = 1e-4          # 相对容差：万分之一（指数点位大，按比例给余量）
TOL_PCT = 0.01          # 涨跌幅容差：0.01 个百分点
TOL_VOL_RATIO = 0.05    # 成交额中位数比值容差（±5%）
NEAR_WINDOW = 20        # 「近期」窗口：最近 20 个交易日。指标最长的回看窗口也就 20 日


def load(path: Path) -> dict[str, dict[str, dict]]:
    """CSV → {symbol: {date: row}}。"""
    data: dict[str, dict[str, dict]] = defaultdict(dict)
    with Path(path).open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            sym = (row.get("symbol") or "").strip().upper()
            date = (row.get("date") or "").strip()[:10]
            if not sym or not date:
                continue
            rec = {"date": date, "symbol": sym}
            for f in PRICE_FIELDS + ("volume", "amount", "pct_chg"):
                v = (row.get(f) or "").strip()
                try:
                    rec[f] = float(v) if v else None
                except ValueError:
                    rec[f] = None
            data[sym][date] = rec
    return data


def same_price(x: float, y: float) -> bool:
    """容差随价格量级走：4 元的股票给 1 分钱，4000 点的指数给 0.4 点。"""
    return abs(x - y) <= max(TOL_CENT, TOL_REL * max(abs(x), abs(y)))


def compare(a: dict, b: dict) -> dict:
    """按 (symbol, date) 对齐两份数据，返回统计。"""
    symbols = sorted(set(a) | set(b))
    out = {"symbols": []}

    for sym in symbols:
        ra, rb = a.get(sym, {}), b.get(sym, {})
        if not ra or not rb:
            out["symbols"].append({
                "symbol": sym, "common": 0, "exact": 0, "bad": 0, "pct_bad": 0,
                "only_a": len(set(ra) - set(rb)), "only_b": len(set(rb) - set(ra)),
                "max_rel": 0.0, "max_pct": 0.0, "vol_ratio": None, "diffs": [],
                "note": "缺一边",
            })
            continue

        common = sorted(set(ra) & set(rb))
        exact = bad = pct_bad = 0
        max_rel = max_pct = 0.0
        diffs = []
        bad_dates = set()

        for d in common:
            x, y = ra[d], rb[d]
            worst = 0.0
            ok = True
            for f in PRICE_FIELDS:
                xv, yv = x.get(f), y.get(f)
                if xv is None and yv is None:
                    continue
                if xv is None or yv is None:
                    ok = False
                    worst = max(worst, 1.0)
                    continue
                if not same_price(xv, yv):
                    ok = False
                    worst = max(worst, abs(xv - yv) / max(abs(xv), abs(yv), 1e-9))
            exact += ok
            if not ok:
                bad += 1
                bad_dates.add(d)
                max_rel = max(max_rel, worst)
                diffs.append({"date": d,
                              **{f: (x.get(f), y.get(f)) for f in PRICE_FIELDS},
                              "rel": round(worst, 6)})

            px, py = x.get("pct_chg"), y.get("pct_chg")
            if px is not None and py is not None:
                dp = abs(px - py)
                max_pct = max(max_pct, dp)
                if dp > TOL_PCT:
                    pct_bad += 1
            elif (px is None) != (py is None):
                pct_bad += 1

        # 量能：最近 20 个共同交易日的成交额中位数比值（1.000 = 同单位同量级）
        aa = [ra[d]["amount"] for d in common[-20:] if ra[d].get("amount")]
        ab = [rb[d]["amount"] for d in common[-20:] if rb[d].get("amount")]
        ratio = None
        if aa and ab:
            ma = sorted(aa)[len(aa) // 2]
            mb = sorted(ab)[len(ab) // 2]
            ratio = round(ma / mb, 4) if mb else None

        only_a = sorted(set(ra) - set(rb))
        only_b = sorted(set(rb) - set(ra))
        recent = common[-NEAR_WINDOW:]
        out["symbols"].append({
            "symbol": sym, "common": len(common), "exact": exact, "bad": bad,
            "pct_bad": pct_bad, "only_a": len(only_a), "only_b": len(only_b),
            "near_bad": len([d for d in recent if d in bad_dates]),
            "near_n": len(recent),
            "only_a_dates": only_a[:5], "only_b_dates": only_b[:5],
            "max_rel": max_rel, "max_pct": max_pct, "vol_ratio": ratio,
            "diffs": diffs[:5], "note": "",
        })
    return out


def _vol_ratio_ok(ratio: float | None) -> bool:
    return ratio is None or abs(ratio - 1.0) <= TOL_VOL_RATIO


def verdict(row: dict) -> str:
    """判词：先看涨跌幅与成交额量级（原始数据是否不同），再看价格与近期窗口。"""
    if row["common"] == 0:
        return "无可比数据"
    if row["pct_bad"] > 0:
        return f"原始数据不同（涨跌幅 {row['pct_bad']} 根不符，最大差 {row['max_pct']:.2f}pp，不可换源）"
    if not _vol_ratio_ok(row.get("vol_ratio")):
        return f"原始数据不同（成交额比值 {row['vol_ratio']:.3f} 偏离 1.0，不可换源）"
    near_bad, near_n = row.get("near_bad", 0), row.get("near_n", 0)
    if row["bad"] == 0:
        return "完全一致（可直接换源）"
    if near_bad > 0:
        return f"近期就不一致（近 {near_n} 日 {near_bad} 根不符，不可换源）"
    return f"复权口径差异（涨幅全一致，价差≤{row['max_rel']:.2%}，换源可行但勿混用历史）"


def render_md(res: dict, la: str, lb: str) -> str:
    syms = res["symbols"]
    total = sum(r["common"] for r in syms)
    bad = sum(r["bad"] for r in syms)
    pct_bad = sum(r["pct_bad"] for r in syms)

    lines = [f"# 多源一致性：{la} vs {lb}", ""]
    lines.append(f"- 共同交易日（标的×日）：**{total}** 根")
    if total:
        lines.append(f"- 收盘价不一致：**{bad}** 根（{bad / total:.2%}）")
        lines.append(f"- 涨跌幅不一致：**{pct_bad}** 根（{pct_bad / total:.2%}）")
    lines.append("- 容差：价格 `max(0.005 元, 万分之一)`，涨跌幅 0.01 个百分点")
    lines += ["", f"| 标的 | 共同天数 | 价格一致 | 近 20 日一致 | 涨跌幅一致 | 最大价差 | 成交额比值 | 判词 |",
              "|---|---|---|---|---|---|---|---|"]
    for r in syms:
        pct_ok = r["common"] - r["pct_bad"]
        near_ok = r.get("near_n", 0) - r.get("near_bad", 0)
        vr = "" if r["vol_ratio"] is None else f"{r['vol_ratio']:.3f}"
        lines.append(
            f"| {r['symbol']} | {r['common']} | {r['exact']}/{r['common']} | "
            f"{near_ok}/{r.get('near_n', 0)} | {pct_ok}/{r['common']} | "
            f"{r['max_rel']:.2%} | {vr} | {verdict(r)} |"
        )

    detail = [r for r in syms if r["bad"]]
    if detail:
        lines += ["", "## 价格不一致明细（每标的取前 5 根）"]
        for r in detail:
            lines += ["", f"### {r['symbol']}（{r['bad']} 根，最大价差 {r['max_rel']:.2%}）", "",
                      f"| 日期 | open {la} / {lb} | high | low | close |",
                      "|---|---|---|---|---|"]
            for d in r["diffs"]:
                cells = " | ".join(
                    (f"{d[f][0]} / {d[f][1]}" if d[f][0] is not None else "-") for f in PRICE_FIELDS)
                lines.append(f"| {d['date']} | {cells} |")
    else:
        lines += ["", "所有共同交易日的开高低收都在容差内。"]
    return "\n".join(lines) + "\n"


def _w(text: str) -> int:
    """终端显示宽度：CJK/全角算 2 格，其余算 1 格。

    直接用 len() 排表，中文列头会窄一半，表头和数据行对不齐 —— 这类问题不影响
    数值，但会让人以为自己看错了行。所以按显示宽度算，而不是按字符个数。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int, right: bool = False) -> str:
    gap = max(0, width - _w(text))
    return (" " * gap + text) if right else (text + " " * gap)


def print_table(res: dict, la: str, lb: str) -> None:
    rows = [["标的", "共同", "价格一致", "涨幅一致", "最大价差", "额比值", "判词"]]
    for r in res["symbols"]:
        vr = "" if r["vol_ratio"] is None else f"{r['vol_ratio']:.3f}"
        rows.append([
            r["symbol"], str(r["common"]), str(r["exact"]),
            str(r["common"] - r["pct_bad"]), f"{r['max_rel']:.2%}", vr, verdict(r),
        ])
    widths = [max(_w(row[i]) for row in rows) for i in range(6)]
    print(f"对比 {la} vs {lb}")
    print("=" * 100)
    for idx, row in enumerate(rows):
        cells = [_pad(row[0], widths[0])]
        cells += [_pad(row[i], widths[i], right=True) for i in range(1, 6)]
        cells.append(row[6])
        print("  ".join(cells))


def main() -> int:
    ap = argparse.ArgumentParser(description="多源行情一致性比对")
    ap.add_argument("--a", required=True)
    ap.add_argument("--b", required=True)
    ap.add_argument("--label-a", default="A")
    ap.add_argument("--label-b", default="B")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    res = compare(load(Path(args.a)), load(Path(args.b)))

    print_table(res, args.label_a, args.label_b)

    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(render_md(res, args.label_a, args.label_b), encoding="utf-8")
        print(f"\n报告：{args.out}")

    bad = sum(r["bad"] for r in res["symbols"])
    pct_bad = sum(r["pct_bad"] for r in res["symbols"])
    vol_bad = sum(1 for r in res["symbols"] if not _vol_ratio_ok(r.get("vol_ratio")))
    total = sum(r["common"] for r in res["symbols"])
    print(f"\n合计 {total} 根共同交易日：价格不一致 {bad} 根，涨跌幅不一致 {pct_bad} 根，成交额异常 {vol_bad} 个标的")
    return 0 if (total > 0 and bad == 0 and pct_bad == 0 and vol_bad == 0) else 1


if __name__ == "__main__":
    sys.exit(main())
