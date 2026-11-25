# -*- coding: utf-8 -*-
"""变点检测：CUSUM（累积和），参考窗口滚动。

为什么不用「比基线高 2pp 就算变差」：监控数据信噪比很低，某天高一点往往是抽样波动；
而连续几天小幅偏高，累计起来才是真的漂移。CUSUM 正是为这种「慢慢变坏」设计的 ——
它不看单点，看**累积偏离**。

    S_t = max(0, S_{t-1} + (x_t − μ_t − k·σ_t))
    μ_t, σ_t = 前 window 个点的中位数 / 1.4826×MAD（**不含当前点**）

两个设计决定，都是踩过坑才有的：

1. **参考窗口滚动，不用全局均值。** 一开始用「序列前段」当基线，结果前段正好是最 volatile
   的启动期，σ 被撑到 20pp，于是 35.7% 的尖峰连 1σ 都不到，永远不触发。
   滚动参考让 σ 反映「最近正常时的波动」，尖峰立刻就显形。
2. **中位数 + MAD，不用均值 + 标准差。** 尖峰本身会把均值和 σ 一起抬高，
   相当于自己把自己的异常吃掉。

只做向上漂移（变差）。好转不需要报警，S 会自然归零。
"""

from __future__ import annotations

import math

MAD_TO_SD = 1.4826      # 正态下 MAD → σ 的换算系数

#: σ 的下限。质检量常在 20~40 通，p≈0.03 时二项标准误 ≈ sqrt(.03*.97/30) ≈ 3pp，
#: 比这更小的 σ 会让「一天多一条不通过」就报 5σ，纯属自己吓自己。
FLOOR_SD = 0.03


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _robust_sd(values: list[float]) -> float:
    med = _median(values)
    return MAD_TO_SD * _median([abs(v - med) for v in values])


def detect(series: list, window: int = 7, k: float = 0.5, h: float = 4.0,
           min_points: int = 8) -> dict:
    """``series`` 是按时间升序的比率序列（可含空值）。返回变点信息。"""
    points = [(i, v) for i, v in enumerate(series) if v is not None]
    if len(points) < max(min_points, window + 2):
        return {"triggered": False,
                "reason": f"样本不足（{len(points)} 个有效点，至少 {max(min_points, window + 2)}）"}

    s = 0.0
    peak = 0.0
    first = None
    peak_at = None
    peak_sd = FLOOR_SD
    last_sd = FLOOR_SD
    for idx, (i, v) in enumerate(points):
        if idx < window:
            continue
        ref = [v2 for _, v2 in points[idx - window:idx]]
        mu = _median(ref)
        sd = max(_robust_sd(ref), FLOOR_SD)
        last_sd = sd
        s = max(0.0, s + (v - mu - k * sd))
        if s > peak:
            peak, peak_at, peak_sd = s, i, sd
        if first is None and s > h * sd:
            first = i

    return {
        "triggered": first is not None,
        "index": first,
        "peak_index": peak_at,
        "score": round(peak / peak_sd, 2) if peak_sd else 0.0,      # 峰值（σ）
        "current": round(s / last_sd, 2) if last_sd else 0.0,       # 当前累积（σ）
        "k": k,
        "h": h,
        "window": window,
        "points": len(points),
    }


def describe(result: dict, dates: list[str]) -> str:
    """把变点结果翻成一句话。触发过但已回落 ≠ 已经好了，要说清楚。"""
    if result.get("reason"):
        return result["reason"]
    h = result["h"]
    if not result["triggered"]:
        return (f"无累积漂移（峰值 {result['score']}σ，阈值 {h}σ；"
                f"参考窗口 {result['window']} 个有数日）")

    i = result["index"]
    when = dates[i] if i is not None and i < len(dates) else "?"
    since = (len(dates) - i) if i is not None and i < len(dates) else 0
    cur = result.get("current", 0.0)
    if cur > h:
        return (f"自 {when} 起向上漂移，当前累积 {cur}σ（峰值 {result['score']}σ，阈值 {h}σ），"
                f"已持续 {since} 个有数日")
    return (f"自 {when} 起曾触发（峰值 {result['score']}σ），当前回落至 {cur}σ —— "
            f"漂移暂停，但未回到底部，别急着判定恢复")
