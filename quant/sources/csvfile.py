# -*- coding: utf-8 -*-
"""本地 CSV 源：离线重放 / 单元测试 / 换源兜底都用它。

存在的意义不是「支持 CSV」这么简单 —— 它让分析和渲染可以在**完全不联网**的情况下
跑同一条代码路径。测试喂构造数据、断网时重放上次落地的数据，走的都是这里的解析器，
所以「测试通过」这件事才和线上行为对得上。

列名只要包含 date / open / high / low / close 即可，其它可选：

    date,symbol,open,high,low,close,pre_close,pct_chg,volume,amount

``symbol`` 缺省时用文件名（``600519.SH.csv`` → ``600519.SH``）。
``pct_chg`` 缺省时按 ``close/pre_close-1`` 反推；两列都没有就留空（分析层会跳过）。
"""

from __future__ import annotations

import csv
from pathlib import Path

from .base import (Bar, Fetched, SourceError, SymbolMeta, bar_is_final, infer_kind,
                   market_of, normalize_symbol)

_REQUIRED = ("date", "open", "high", "low", "close")
_ALIASES = {
    "日期": "date", "时间": "date",
    "开盘": "open", "最高": "high", "最低": "low", "收盘": "close",
    "昨收": "pre_close", "涨跌幅": "pct_chg", "成交量": "volume", "成交额": "amount",
}


def _pick(row: dict, key: str) -> str:
    for name, canonical in _ALIASES.items():
        if canonical == key and name in row:
            return (row[name] or "").strip()
    return (row.get(key) or "").strip()


def read(path: Path) -> list[Fetched]:
    """读一个 CSV（可含多个标的），按标的聚合成 :class:`Fetched`。"""
    path = Path(path)
    if not path.exists():
        raise SourceError(f"文件不存在：{path}")

    default_symbol = ""
    stem = path.stem
    try:
        default_symbol = normalize_symbol(stem)
    except SourceError:
        default_symbol = ""

    groups: dict[str, list[Bar]] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise SourceError(f"{path.name} 是空文件")
        headers = {(h or "").strip().lower() for h in reader.fieldnames}
        missing = [c for c in _REQUIRED if c not in headers]
        if missing:
            raise SourceError(f"{path.name} 缺列：{', '.join(missing)}")

        for row in reader:
            row = {(k or "").strip().lower(): v for k, v in row.items()}
            raw_symbol = _pick(row, "symbol") or default_symbol
            if not raw_symbol:
                raise SourceError(f"{path.name} 里有行没有 symbol，文件名也不是标的代码")
            symbol = normalize_symbol(raw_symbol)
            date = _pick(row, "date")[:10]
            if not date:
                continue
            try:
                close = float(_pick(row, "close"))
                pre_close = _pick(row, "pre_close")
                pct_raw = _pick(row, "pct_chg")
                bars = groups.setdefault(symbol, [])
                pct = float(pct_raw) if pct_raw else (
                    round((close / float(pre_close) - 1) * 100, 4) if pre_close else None)
                # ``is_final`` 优先信取数时写下的值：上午抓的盘中数据下午再导入，
                # 若按「现在收没收盘」重判，就会把上午的半日成交当收盘价。
                # 没有这一列（用户自己整理的 CSV）才按当前时刻推断。
                final_raw = (row.get("is_final") or "").strip()
                is_final = int(float(final_raw)) if final_raw else bar_is_final(date)
                bars.append(Bar(
                    date=date, symbol=symbol,
                    open=float(_pick(row, "open")), high=float(_pick(row, "high")),
                    low=float(_pick(row, "low")), close=close,
                    pre_close=float(pre_close) if pre_close else None,
                    pct_chg=pct,
                    volume=float(_pick(row, "volume") or 0) or None,
                    amount=float(_pick(row, "amount") or 0) or None,
                    is_final=is_final,
                    source="csv",
                ))
            except ValueError:
                continue                              # 脏行跳过，由质量闸门记账

    if not groups:
        raise SourceError(f"{path.name} 里没有可用的行情行")

    out: list[Fetched] = []
    for symbol, bars in groups.items():
        bars.sort(key=lambda b: b.date)
        out.append(Fetched(
            symbol=symbol, bars=bars,
            meta=SymbolMeta(symbol=symbol, name="", market=market_of(symbol),
                            kind=infer_kind(symbol), source="csv", secid=""),
            raw_path=str(path), note=f"{len(bars)} 行",
        ))
    return out
