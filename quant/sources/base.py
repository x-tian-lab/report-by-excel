# -*- coding: utf-8 -*-
"""数据源适配层：把「外部怎么给我」和「内部怎么存」隔开。

为什么需要这一层
----------------
行情接口的字段顺序、代码格式（``600519`` / ``600519.SH`` / ``1.600519``）、
涨跌幅是百分数还是小数、当天的 K 线收没收盘 —— 每个源都不一样。
如果这些差异漏到分析代码里，换个源就得改一遍分析、改一遍渲染，前视自检也会失效。

所以约定一条边界：

* **源**只负责「取回 + 归一到 :class:`Bar`」；
* **适配器**（:mod:`quant.sources.market`）只负责「去重、入库、记账」；
* 分析层只认 :class:`Bar`，永远不知道数据是爬的还是读的 CSV。

这条边界还带来两个好处：离线重放（读落地文件）和单元测试（喂构造数据）
走的是**同一条代码路径**，测试不用联网。

统一口径
--------
* 代码统一 ``600519.SH``（大写市场后缀），源站内部 id 另存 ``secid``；
* 价格是元；``volume`` 是**股**（东方财富接口给的是「手」，已在
  :mod:`quant.sources.eastmoney` 里 ×100 换算；腾讯/新浪/baostock 本来就是股）；
  ``amount`` 是元；
* ``pct_chg`` 是**百分数**（``1.38`` 表示 +1.38%），跟源站一致，不在这里换成小数 ——
  换成小数容易和「收益率」混淆，分析层用的时候自己除以 100；
* ``is_final=0`` 表示这根 K 线还没收盘（盘中抓的），任何「收盘价」口径都要排除它。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _SH_TZ = ZoneInfo("Asia/Shanghai")
except Exception:  # pragma: no cover - Windows 缺少 tzdata 时回退 UTC+8
    _SH_TZ = timezone(timedelta(hours=8))


class SourceError(RuntimeError):
    """取数失败。调用方要显式处理，不许静默返回空列表。"""


@dataclass(frozen=True)
class Bar:
    """一根日线。字段与 ``fact_bar`` 一一对应。"""

    date: str          # 2026-11-24
    symbol: str        # 600519.SH
    open: float
    high: float
    low: float
    close: float
    pre_close: float | None = None
    pct_chg: float | None = None      # 百分数
    volume: float | None = None
    amount: float | None = None
    is_final: int = 1
    source: str = ""

    def as_row(self) -> dict:
        return {
            "date": self.date, "symbol": self.symbol,
            "open": self.open, "high": self.high, "low": self.low, "close": self.close,
            "pre_close": self.pre_close, "pct_chg": self.pct_chg,
            "volume": self.volume, "amount": self.amount,
            "is_final": self.is_final, "source": self.source,
        }


@dataclass
class SymbolMeta:
    symbol: str
    name: str = ""
    market: str = ""
    kind: str = "stock"          # stock / index
    source: str = ""
    secid: str = ""


@dataclass
class Fetched:
    """一次取数的结果：数据 + 元信息 + 过程记录。"""

    symbol: str
    bars: list[Bar] = field(default_factory=list)
    meta: SymbolMeta | None = None
    raw_path: str = ""           # 落地原始文件（审计用）
    note: str = ""


_SYM_RE = re.compile(r"^(\d{6})\.(SH|SZ|BJ)$")

#: 指数代码段 → 市场。只用来做「裸代码」的歧义拦截，完整代码按 _INDEX_SYMBOLS 判定。
_INDEX_HINTS = {"000001", "000300", "000905", "000016", "399001", "399006", "399005"}
_INDEX_SYMBOLS = {
    "000001.SH", "000300.SH", "000905.SH", "000016.SH",
    "399001.SZ", "399006.SZ", "399005.SZ",
}


def normalize_symbol(text: str) -> str:
    """``600519`` / ``600519.sh`` / ``sh600519`` → ``600519.SH``。

    裸 6 位代码按板块推断市场（6/9 开头 → SH，其余 → SZ），
    但指数代码（000001 等）裸写有歧义，会被拒绝 —— 让人明确写 ``000001.SH``。
    """
    s = (text or "").strip().upper().replace(" ", "")
    m = _SYM_RE.match(s)
    if m:
        return f"{m.group(1)}.{m.group(2)}"
    m = re.match(r"^(SH|SZ|BJ)(\d{6})$", s)
    if m:
        return f"{m.group(2)}.{m.group(1)}"
    if re.match(r"^\d{6}$", s):
        if s in _INDEX_HINTS:
            raise SourceError(
                f"{s} 是裸写的指数代码，会和股票代码撞车（如 000001 既是上证指数也是平安银行）。"
                f"请写成 {s}.SH 或 {s}.SZ"
            )
        market = "SH" if s[0] in "69" else "SZ"
        return f"{s}.{market}"
    raise SourceError(f"看不懂的标的代码：{text!r}（应为 600519 或 600519.SH）")


def parse_symbols(text: str) -> list[str]:
    """逗号/空格分隔的一串代码，去重保序。"""
    out: list[str] = []
    for part in re.split(r"[,\s]+", text or ""):
        if not part.strip():
            continue
        sym = normalize_symbol(part)
        if sym not in out:
            out.append(sym)
    if not out:
        raise SourceError("没有给出任何标的代码")
    return out


def market_of(symbol: str) -> str:
    return symbol.split(".")[-1]


def infer_kind(symbol: str) -> str:
    """指数 vs 个股：必须结合市场后缀判断（如 000001.SH 是上证指数，000001.SZ 是平安银行）。"""
    return "index" if symbol.upper() in _INDEX_SYMBOLS else "stock"


def now_stamp() -> str:
    return datetime.now().isoformat(timespec="seconds")


#: 收盘后多久才认为当日 K 线定型（留 5 分钟给结算延迟）。
CLOSE_TIME = (15, 5)


def bar_is_final(date: str, now: datetime | None = None) -> int:
    """这根 K 线是不是「已收盘」（按北京时间 Asia/Shanghai 判定）。

    今天这根在收盘前都不算定型，历史日期一律算定型。**任何源都要过这一步**：
    腾讯的接口在盘中就会返回当天那根（成交额只有半天），新浪要等到第二天才有。
    如果 CSV / 第三方取数器直接把当天那根标成已收盘，「今日涨跌」就会变成
    一个随时在变的临时值，同一份报告早晚各跑一次结论不一样。
    """
    if now is None:
        now = datetime.now(_SH_TZ)
    elif now.tzinfo is not None:
        now = now.astimezone(_SH_TZ)
    if date != now.strftime("%Y-%m-%d"):
        return 1
    return 1 if (now.hour, now.minute) >= CLOSE_TIME else 0
