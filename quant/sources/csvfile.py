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
import math
from pathlib import Path

from .base import (Bar, Fetched, SourceError, SymbolMeta, bar_is_final, infer_kind,
                   market_of, normalize_symbol)

_REQUIRED = ("date", "open", "high", "low", "close")
_ALIASES = {
    "日期": "date", "时间": "date", "交易日期": "date",
    "代码": "symbol", "股票代码": "symbol", "标的代码": "symbol",
    "开盘": "open", "最高": "high", "最低": "low", "收盘": "close",
    "昨收": "pre_close", "前收盘": "pre_close",
    "涨跌幅": "pct_chg", "成交量": "volume", "成交额": "amount",
    "是否收盘": "is_final",
}


def _canon_header(name: str) -> str:
    key = (name or "").strip().lower()
    return _ALIASES.get(key, key)


def _finite_float(raw: str) -> float:
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"non-finite float: {raw!r}")
    return val


def _open_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    last_err: Exception | None = None
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            with path.open("r", encoding=enc, newline="") as fh:
                reader = csv.DictReader(fh)
                if not reader.fieldnames:
                    raise SourceError(f"{path.name} 是空文件")
                return list(reader.fieldnames), list(reader)
        except UnicodeDecodeError as exc:
            last_err = exc
            continue
    raise SourceError(f"{path.name} 无法识别编码（试过 utf-8-sig/utf-8/gb18030/gbk）：{last_err}")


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

    fieldnames, raw_rows = _open_rows(path)
    headers = {_canon_header(h) for h in fieldnames}
    missing = [c for c in _REQUIRED if c not in headers]
    if missing:
        raise SourceError(f"{path.name} 缺列：{', '.join(missing)}")

    groups: dict[str, list[Bar]] = {}
    for raw_row in raw_rows:
        row: dict[str, str] = {}
        for k, v in raw_row.items():
            if k is None:
                continue
            ck = _canon_header(k)
            val = (v or "").strip()
            if ck not in row or not row[ck]:
                row[ck] = val

        raw_symbol = row.get("symbol") or default_symbol
        if not raw_symbol:
            raise SourceError(f"{path.name} 里有行没有 symbol，文件名也不是标的代码")
        symbol = normalize_symbol(raw_symbol)
        date = (row.get("date") or "")[:10]
        if not date:
            continue
        try:
            op = _finite_float(row["open"])
            hi = _finite_float(row["high"])
            lo = _finite_float(row["low"])
            close = _finite_float(row["close"])
            pre_raw = row.get("pre_close") or ""
            pre_val = _finite_float(pre_raw) if pre_raw else None
            pct_raw = row.get("pct_chg") or ""
            if pct_raw:
                pct = _finite_float(pct_raw)
            elif pre_val is not None and pre_val > 0:
                pct = round((close / pre_val - 1) * 100, 4)
            else:
                pct = None

            vol_raw = row.get("volume") or ""
            amt_raw = row.get("amount") or ""
            vol = (_finite_float(vol_raw) or None) if vol_raw else None
            amt = (_finite_float(amt_raw) or None) if amt_raw else None

            # ``is_final`` 优先信取数时写下的值：上午抓的盘中数据下午再导入，
            # 若按「现在收没收盘」重判，就会把上午的半日成交当收盘价。
            # 没有这一列（用户自己整理的 CSV）才按当前时刻推断。
            final_raw = row.get("is_final") or ""
            is_final = int(_finite_float(final_raw)) if final_raw else bar_is_final(date)
            groups.setdefault(symbol, []).append(Bar(
                date=date, symbol=symbol,
                open=op, high=hi, low=lo, close=close,
                pre_close=pre_val,
                pct_chg=pct,
                volume=vol,
                amount=amt,
                is_final=is_final,
                source="csv",
            ))
        except (ValueError, KeyError, ZeroDivisionError):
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
