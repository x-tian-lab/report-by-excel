# -*- coding: utf-8 -*-
"""外部取数器：把开源库（akshare / baostock）的日线落成**统一 CSV**。

为什么不是直接写成 ``quant/sources/xxx.py``
--------------------------------------------
``quant`` 包是零第三方依赖的（纯标准库），这是它能被随手复制、离线重放、
在 CI 里跑起来的前提。为了接一个源就把 pandas + akshare 拖进主包，
等于用「多一个数据源」换「整套工具变重」，不划算。

所以第三方源走**外部取数器**这条路：

    开源库 → 本脚本 → 统一 CSV → ``python -m quant market load x.csv`` → 同一条分析链路

真要把某个源升级成「一等公民」，再把它抄进 ``quant/sources/``（届时用这份 CSV
做回归基准，改坏了立刻看得出来）。

⚠️ 换个库 ≠ 换个数据源
-----------------------
akshare 是个「接口聚合器」，同一个功能背后可能挂在不同后端上：

===================  =====================  ============================
后端                 代表接口               特点
===================  =====================  ============================
东财 (push2/push2his) stock_zh_a_hist_em   字段全、有成交额；**限流最狠**
腾讯                  stock_zh_a_hist_tx    稳、有成交额、支持复权
新浪                  stock_zh_a_hist_sina  稳、有成交额；指数没有成交额
===================  =====================  ============================

所以这里显式暴露 ``--backend``。实测结论写在 ``docs/quant-layer.md`` §10：
东财限流时（``Push2RateLimitError``），腾讯/新浪照样能取 —— 这才是「多源」的意义，
不是多装几个库。

统一口径（与 quant.sources.base 对齐）
--------------------------------------
* ``symbol``：``600519.SH`` 这种大写市场后缀；
* 价格：元；``volume``：**股**（东财是「手」，这里 ×100 换过来）；
* ``amount``：元；``pct_chg``：百分数（``1.38`` = +1.38%）；
* 日期：``YYYY-MM-DD``。

用量::

    python tools/fetch_opensource.py --source baostock --adjust 2 --out .../baostock_qfq.csv
    python tools/fetch_opensource.py --source akshare --backend tx --adjust qfq --out .../tx_qfq.csv
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from quant.sources.base import bar_is_final, infer_kind  # noqa: E402  与主链路同一套判断

DEFAULT_SYMBOLS = [
    "000001.SH", "000300.SH", "399001.SZ", "399006.SZ",
    "600519.SH", "000858.SZ", "300750.SZ", "601318.SH",
]

INDEX_SYMBOLS = {
    "000001.SH", "000300.SH", "000905.SH", "000016.SH",
    "399001.SZ", "399006.SZ", "399005.SZ",
}

COLUMNS = ["date", "symbol", "open", "high", "low", "close",
           "pre_close", "pct_chg", "volume", "amount", "is_final"]

_COL_ALIASES = {
    "日期": "date", "时间": "date",
    "开盘": "open", "最高": "high", "最低": "low", "收盘": "close",
    "昨收": "pre_close", "前收盘": "pre_close",
    "涨跌幅": "pct_chg", "成交量": "volume", "成交额": "amount",
}


def split_symbol(symbol: str) -> tuple[str, str, str]:
    """``600519.SH`` → (``600519``, ``SH``, ``stock``)；``000001.SZ`` 是平安银行而非指数。"""
    sym = symbol.strip().upper()
    code, market = sym.split(".")
    kind = "index" if sym in INDEX_SYMBOLS else infer_kind(sym)
    return code, market, kind


def _rows_from_df(df, sym: str, start: str, end: str, vol_factor: float = 1.0,
                  source: str = "") -> list[dict]:
    """把各家 DataFrame 压成统一行（兼容中文列名，先按日期升序再推算昨收/涨跌幅）。"""
    s, e = f"{start[:4]}-{start[4:6]}-{start[6:8]}", f"{end[:4]}-{end[4:6]}-{end[6:8]}"
    cols: dict[str, str] = {}
    for c in df.columns:
        raw = str(c).strip()
        canon = _COL_ALIASES.get(raw, raw.lower())
        if canon not in cols:
            cols[canon] = c

    raw_rows: list[dict] = []
    for _, r in df.iterrows():
        d = str(r[cols["date"]])[:10]
        if d < s or d > e:
            continue
        close = float(r[cols["close"]])
        vol = r[cols["volume"]] if "volume" in cols else None
        amt = r[cols["amount"]] if "amount" in cols else None
        pct = r[cols["pct_chg"]] if "pct_chg" in cols else None
        pre = r[cols["pre_close"]] if "pre_close" in cols else None
        raw_rows.append({
            "date": d, "symbol": sym,
            "open": float(r[cols["open"]]), "high": float(r[cols["high"]]),
            "low": float(r[cols["low"]]), "close": close,
            "pre_close": float(pre) if pre is not None and pre == pre and str(pre).strip() != "" else None,
            "pct_chg": float(pct) if pct is not None and pct == pct and str(pct).strip() != "" else None,
            "volume": float(vol) * vol_factor if vol is not None and vol == vol and str(vol).strip() != "" else None,
            "amount": float(amt) if amt is not None and amt == amt and str(amt).strip() != "" else None,
            "is_final": bar_is_final(d),
        })

    # 先按交易日升序排列，再根据前一根收盘价补全缺失的 pre_close / pct_chg
    raw_rows.sort(key=lambda x: x["date"])
    prev_close = None
    for row in raw_rows:
        pre = row["pre_close"]
        pct = row["pct_chg"]
        close = row["close"]
        if pre is None and prev_close is not None:
            pre = prev_close
            row["pre_close"] = pre
        if pct is None and pre is not None and pre > 0:
            row["pct_chg"] = round((close / pre - 1) * 100, 4)
        prev_close = close
    return raw_rows


# --------------------------------------------------------------------- akshare
def fetch_one_akshare(ak, backend: str, sym: str, start: str, end: str,
                      adjust: str) -> list[dict]:
    """取单个标的。抽出来是为了让自测脚本能逐标的计时，也方便单点重试。"""
    code, market, kind = split_symbol(sym)
    tag = f"{market.lower()}{code}"          # sh600519 / sz399001 / bj835185
    if backend == "em":
        fn = "index_zh_hist_em" if kind == "index" else "stock_zh_a_hist_em"
        api = getattr(ak, fn)
        kw = dict(symbol=code, period="daily", start_date=start, end_date=end)
        if kind != "index":
            kw["adjust"] = adjust
        return _rows_from_df(api(**kw), sym, start, end, 100.0)      # 手 → 股
    if backend == "tx":
        if kind == "index":
            return _rows_from_df(ak.index_zh_daily_tx(symbol=tag), sym, start, end)
        return _rows_from_df(
            ak.stock_zh_a_hist_tx(symbol=tag, start_date=start, end_date=end,
                                  adjust=adjust), sym, start, end)
    if backend == "sina":
        if kind == "index":
            return _rows_from_df(ak.index_zh_daily_sina(symbol=tag), sym, start, end)
        return _rows_from_df(
            ak.stock_zh_a_hist_sina(symbol=tag, period="daily", start_date=start,
                                    end_date=end, adjust=adjust), sym, start, end)
    raise ValueError(f"不认识的 backend：{backend}")


def fetch_akshare(symbols: list[str], start: str, end: str, adjust: str,
                  backend: str) -> dict[str, list[dict]]:
    import akshare as ak

    out: dict[str, list[dict]] = {}
    for sym in symbols:
        try:
            rows = fetch_one_akshare(ak, backend, sym, start, end, adjust)
        except Exception as exc:                       # 单个标的失败不拖垮整批
            print(f"  !! {sym} 失败：{type(exc).__name__}: {str(exc)[:120]}")
            rows = []

        out[sym] = rows
        if rows:
            print(f"  {sym:12s} {len(rows):5d} 根  {rows[0]['date']} ~ {rows[-1]['date']}"
                  f"  vol×{100 if backend == 'em' else 1}")
        else:
            print(f"  !! {sym:12s} 空表")
    return out


# -------------------------------------------------------------------- baostock
def fetch_baostock(symbols: list[str], start: str, end: str, adjustflag: str) -> dict[str, list[dict]]:
    import baostock as bs

    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"baostock 登录失败：{lg.error_msg}")
    print(f"  baostock 已登录（{lg.error_msg}）")

    fields = "date,open,high,low,close,preclose,volume,amount,pctChg"
    out: dict[str, list[dict]] = {}
    try:
        for sym in symbols:
            code, market, _kind = split_symbol(sym)
            rs = bs.query_history_k_data_plus(
                f"{market.lower()}.{code}", fields,
                start_date=f"{start[:4]}-{start[4:6]}-{start[6:8]}",
                end_date=f"{end[:4]}-{end[4:6]}-{end[6:8]}",
                frequency="d", adjustflag=adjustflag,
            )
            if rs.error_code != "0":
                print(f"  !! {sym} 查询失败：{rs.error_msg}")
                out[sym] = []
                continue
            rows = []
            while rs.next():
                d = dict(zip(rs.fields, rs.get_row_data()))
                if not d["close"]:
                    continue                       # 停牌日返回空串
                rows.append({
                    "date": d["date"], "symbol": sym,
                    "open": float(d["open"]), "high": float(d["high"]),
                    "low": float(d["low"]), "close": float(d["close"]),
                    "pre_close": float(d["preclose"]) if d["preclose"] else None,
                    "pct_chg": float(d["pctChg"]) if d["pctChg"] else None,
                    "volume": float(d["volume"]) if d["volume"] else None,   # 本身就是股
                    "amount": float(d["amount"]) if d["amount"] else None,
                    "is_final": bar_is_final(d["date"]),
                })
            out[sym] = rows
            print(f"  {sym:12s} {len(rows):5d} 根" if rows else f"  !! {sym} 空表（baostock）")
    finally:
        bs.logout()
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="开源行情库 → 统一 CSV")
    ap.add_argument("--source", required=True, choices=["akshare", "baostock"])
    ap.add_argument("--backend", default="em", choices=["em", "tx", "sina"],
                    help="akshare 背后的后端：em 东财（限流）/ tx 腾讯 / sina 新浪")
    ap.add_argument("--symbols", default=",".join(DEFAULT_SYMBOLS))
    ap.add_argument("--start", default="20250101")
    ap.add_argument("--end", default="20261125")
    ap.add_argument("--adjust", default="",
                    help="akshare: '' 不复权 / qfq / hfq；baostock: 3 不复权 / 2 前复权 / 1 后复权")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    print(f"源 {args.source}"
          f"{'' if args.source != 'akshare' else ' / 后端 ' + args.backend}"
          f"　标的 {len(symbols)} 个　{args.start}~{args.end}　adjust={args.adjust!r}")

    if args.source == "akshare":
        data = fetch_akshare(symbols, args.start, args.end, args.adjust, args.backend)
    else:
        data = fetch_baostock(symbols, args.start, args.end, args.adjust or "3")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with out_path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS)
        w.writeheader()
        for rows in data.values():
            w.writerows(rows)
            total += len(rows)
    print(f"写入 {out_path}　{total} 根 / {sum(1 for r in data.values() if r)} 个标的")

    for sym, rows in data.items():
        if rows:
            r = rows[-1]
            print(f"  抽查 {sym} {r['date']} close={r['close']} "
                  f"vol={(r['volume'] or 0):.0f} amt={(r['amount'] or 0):.0f}")
            break
    return 0 if total else 1


if __name__ == "__main__":
    sys.exit(main())
