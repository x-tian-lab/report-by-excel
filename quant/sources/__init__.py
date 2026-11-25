# -*- coding: utf-8 -*-
"""源注册表 + 取数门面。

分析代码只调 :func:`pull`，不直接 ``import`` 具体源 —— 换源（或改成读落地文件）
只改这里的映射，分析和渲染一行不用动。

失败策略：单个标的失败**不拖垮整批**，错误记进 :attr:`PullReport.failures`，
由上层决定是「警告后继续」还是「整体中止」。但全部失败一定抛错，
不返回空列表假装成功 —— 空数据和没有数据是两件事。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from . import csvfile, eastmoney
from .base import (Bar, Fetched, SourceError, SymbolMeta, infer_kind, market_of,
                   normalize_symbol, now_stamp, parse_symbols)

SOURCES = {
    "eastmoney": eastmoney,
    "csv": csvfile,
}

#: 默认观察池：4 个宽基指数 + 4 只权重股。指数看环境，个股看结构。
DEFAULT_SYMBOLS = ["000001.SH", "399001.SZ", "399006.SZ", "000300.SH",
                   "600519.SH", "300750.SZ", "601318.SH", "000858.SZ"]

POLITE_GAP = 0.6       # 两次请求之间的间隔，别把公开接口打爆
FAIL_GAP = 3.0         # 失败后的冷却，优先怀疑限流
BREAKER = 3            # 连续失败这么多次就停下来，别再连环撞墙


@dataclass
class PullReport:
    fetched: list[Fetched] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)   # (symbol, 原因)
    source: str = "eastmoney"
    started_at: str = field(default_factory=now_stamp)
    note: str = ""          # 熔断/降级说明，给用户看的

    @property
    def bars(self) -> int:
        return sum(len(f.bars) for f in self.fetched)

    @property
    def symbols(self) -> list[str]:
        return [f.symbol for f in self.fetched]


def pull(symbols: list[str] | None = None, days: int = 250,
         source: str = "eastmoney", raw_dir: Path | None = None) -> PullReport:
    """按源取回一批标的的日线。

    公开接口会限流，所以这里带**熔断**：连续失败 3 次就停手并说明原因，
    而不是把剩下 5 个标的也各撞一次墙 —— 那只会让限流更久。
    已经入库的数据不受影响，照样能出简报。
    """
    source = (source or "eastmoney").lower()
    if source not in SOURCES:
        raise SourceError(f"未知数据源：{source}（可用：{', '.join(SOURCES)}）")

    mod = SOURCES[source]
    report = PullReport(source=source)
    todo = symbols or list(DEFAULT_SYMBOLS)

    if source == "csv":
        raise SourceError("csv 源请用 `python -m quant market load <文件>`，不要走 pull()")

    consecutive = 0
    for i, sym in enumerate(todo):
        if i:
            time.sleep(POLITE_GAP)
        try:
            report.fetched.append(mod.fetch(sym, days=days, raw_dir=raw_dir))
            consecutive = 0
        except SourceError as exc:
            report.failures.append((sym, str(exc)))
            consecutive += 1
            if consecutive >= BREAKER:
                rest = todo[i + 1:]
                report.failures.extend((s, "已跳过（限流保护）") for s in rest)
                report.note = (f"连续 {consecutive} 个标的要求失败，疑似被限流，已停止后续 "
                               f"{len(rest)} 个请求；库里的历史数据仍然可用，稍后重试即可")
                break
            time.sleep(FAIL_GAP)

    if not report.fetched:
        detail = "；".join(f"{s}: {e}" for s, e in report.failures[:3])
        raise SourceError(f"全部 {len(todo)} 个标的都取数失败 —— {detail}")
    return report


def load_csv(paths: list[Path]) -> PullReport:
    """从本地 CSV 重放（离线 / 测试）。"""
    report = PullReport(source="csv")
    for p in paths:
        try:
            for item in csvfile.read(Path(p)):
                report.fetched.append(item)
        except SourceError as exc:
            report.failures.append((str(p), str(exc)))
    if not report.fetched:
        raise SourceError("CSV 里没有解析出任何行情")
    return report


__all__ = ["Bar", "Fetched", "SymbolMeta", "SourceError", "PullReport",
           "SOURCES", "DEFAULT_SYMBOLS", "pull", "load_csv",
           "normalize_symbol", "parse_symbols", "infer_kind", "market_of"]
