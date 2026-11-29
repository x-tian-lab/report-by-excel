# -*- coding: utf-8 -*-
"""东方财富日线源（``push2his`` 接口）。

为什么选它当默认源：免费、无 key、一次能拉回几年日线、字段里直接带涨跌幅和成交额。
但它有三个必须处理的坑，不处理就会污染分析：

1. **字段顺序是位置约定**，不是名字。``f52=开, f53=收, f54=高, f55=低`` ——
   开盘/收盘/最高/最低的顺序和直觉不一致，写错一个字母整张表的价格就是错的；
2. **当天那根 K 线在盘中是残缺的**（成交额只有半天的量）。抓下来的话，
   「今日涨跌幅」会变成随时在变的临时值，报告前后两次跑结论不一样。
   所以盘中抓到的末根标 ``is_final=0``，分析层不把它当收盘价；
3. **``rc`` 为 0 不代表有数据**，``data`` 可能是 ``null``（代码写错、已退市）。

原始响应会落一份 JSON 到 ``quant/data/raw/eastmoney/``：出问题时能对着原文核，
不用重新猜当时接口返回了什么。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from .base import (Bar, Fetched, SourceError, SymbolMeta, bar_is_final, infer_kind,
                   market_of, normalize_symbol, now_stamp)

API = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
FIELDS2 = "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61"
CLOSE_TIME = (15, 5)      # 收盘后 5 分钟才认为日线定型，避开结算延迟


def secid_of(symbol: str) -> str:
    """``600519.SH`` → ``1.600519``；``000001.SZ`` → ``0.000001``。"""
    code, mk = symbol.split(".")
    return f"{1 if mk == 'SH' else 0}.{code}"


def _is_final(date: str, now: datetime | None = None) -> int:
    """今天这根 K 线在收盘前都不算定型。逻辑住在 base，CSV 源共用同一套判断。"""
    return bar_is_final(date, now)


def _get(url: str, timeout: int = 15, retries: int = 3) -> dict:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                       "Referer": "https://quote.eastmoney.com/"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            last = exc
            time.sleep(0.8 * (attempt + 1))
    raise SourceError(f"行情接口连续 {retries} 次失败：{last}")


def fetch(symbol: str, days: int = 250, raw_dir: Path | None = None,
          klt: int = 101, fqt: int = 1, timeout: int = 15) -> Fetched:
    """拉一个标的最近 ``days`` 根日线。``fqt=1`` 前复权（做技术指标要用复权价）。"""
    symbol = normalize_symbol(symbol)
    secid = secid_of(symbol)
    end = datetime.now()
    beg = end - timedelta(days=int(days * 1.7) + 30)     # 交易日约占自然日 7 成，多留余量
    params = {
        "secid": secid, "klt": str(klt), "fqt": str(fqt),
        "beg": beg.strftime("%Y%m%d"), "end": end.strftime("%Y%m%d"),
        "fields1": "f1,f2,f3,f4,f5,f6", "fields2": FIELDS2,
    }
    url = f"{API}?{urllib.parse.urlencode(params)}"
    payload = _get(url, timeout=timeout)

    if payload.get("rc") not in (0, None):
        raise SourceError(f"{symbol} 接口返回 rc={payload.get('rc')}")
    data = payload.get("data")
    if not data or not data.get("klines"):
        raise SourceError(f"{symbol} 没有返回任何 K 线（代码可能不存在或已退市）")

    raw_path = ""
    if raw_dir is not None:
        raw_dir.mkdir(parents=True, exist_ok=True)
        raw_path = str(raw_dir / f"{symbol.replace('.', '_')}_{klt}_{fqt}.json")
        Path(raw_path).write_text(
            json.dumps({"fetched_at": now_stamp(), "url": url, "payload": payload},
                       ensure_ascii=False),
            encoding="utf-8",
        )

    bars: list[Bar] = []
    for line in data["klines"]:
        f = line.split(",")
        if len(f) < 7:
            continue
        try:
            bars.append(Bar(
                date=f[0], symbol=symbol,
                open=float(f[1]), close=float(f[2]), high=float(f[3]), low=float(f[4]),
                # f56 是「手」（1 手 = 100 股）。同一根 K 线腾讯/新浪给的是股，
                # 这里 ×100 换成股，否则跨源一比就差 100 倍 —— 比值型指标看不出问题，
                # 一旦算换手、成交额占比、资金流，错得毫无征兆。
                volume=float(f[5]) * 100, amount=float(f[6]),
                pct_chg=float(f[8]) if len(f) > 8 and f[8] not in ("", "-") else None,
                pre_close=round(float(f[2]) - float(f[9]), 4)
                if len(f) > 9 and f[9] not in ("", "-") else None,
                is_final=_is_final(f[0]),
                source="eastmoney",
            ))
        except ValueError:
            continue        # 停牌日源站会给空值，跳过比编造好

    if not bars:
        raise SourceError(f"{symbol} 的 K 线全部解析失败")

    meta = SymbolMeta(symbol=symbol, name=str(data.get("name") or "").replace(" ", ""),
                      market=market_of(symbol), kind=infer_kind(symbol),
                      source="eastmoney", secid=secid)
    return Fetched(symbol=symbol, bars=bars, meta=meta, raw_path=raw_path,
                   note=f"{len(bars)} 根日线")
