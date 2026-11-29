# -*- coding: utf-8 -*-
"""度量与统计工具 —— 中间层真正「量化」的地方。

三件事，上游日报都没有：

1. **Wilson score interval**：小样本下的比率不能直接比。
   35 通里 3 条不通过是 8.57%，但 95% 置信区间是 [2.9%, 22.4%] ——
   在这个区间下，「今天比昨天差」这种话根本说不出口。日报只给点估计，
   中间层给区间，才能挡住「拿噪声当结论」。
2. **稳健 z（MAD）**：日数据只有十几个点，均值和标准差会被极端值带跑。
   用中位数 + 绝对中位差，再乘 0.6745 换算成 z 量纲。
3. **共同语言效应量（Cohen's h）**：两个比率差多少才叫差 —— 按效应量分级，
   而不是按「涨了 2 个百分点」这种和分母无关的说法。
"""

from __future__ import annotations

import math
import statistics

Z95 = 1.959963984540054


def rate(num: float, den: float) -> float:
    """比率（0~1）。分母为 0 时返回 0.0 而不是抛异常。"""
    return (num / den) if den else 0.0


def pct(value: float, digits: int = 2) -> float:
    return round(value * 100, digits)


def wilson(fails: int, volume: int, z: float = Z95) -> tuple[float, float]:
    """Wilson 得分区间：返回 (lo, hi)，都是 0~1 的比率。

    比正态近似好在：n 小、p 接近 0 或 1 时仍然不越界，也不会给出负下界。
    """
    if volume <= 0:
        return (0.0, 0.0)
    p = min(max(fails / volume, 0.0), 1.0)
    denom = 1 + z * z / volume
    center = (p + z * z / (2 * volume)) / denom
    radicand = max(0.0, p * (1 - p) / volume + z * z / (4 * volume * volume))
    half = (z / denom) * math.sqrt(radicand)
    return (max(0.0, center - half), min(1.0, center + half))


def ci_text(fails: int, volume: int) -> str:
    lo, hi = wilson(fails, volume)
    return f"[{lo * 100:.1f}%, {hi * 100:.1f}%]"


def ci_overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    """两个区间是否重叠 —— 重叠即「差异不显著」，不做结论。"""
    return not (a[1] < b[0] or b[1] < a[0])


def cohens_h(p1: float, p2: float) -> float:
    """两个比率的效应量。|h|<0.2 可忽略，0.2~0.5 小，0.5~0.8 中，>0.8 大。"""
    def phi(p: float) -> float:
        return 2 * math.asin(math.sqrt(min(max(p, 0.0), 1.0)))
    return abs(phi(p1) - phi(p2))


def effect_label(h: float) -> str:
    if h < 0.2:
        return "可忽略"
    if h < 0.5:
        return "小"
    if h < 0.8:
        return "中"
    return "大"


def median_mad(values: list[float]) -> tuple[float, float]:
    """中位数与绝对中位差（MAD）。样本不足时 MAD 退化为 0。"""
    if not values:
        return (0.0, 0.0)
    med = statistics.median(values)
    mad = statistics.median([abs(v - med) for v in values]) if len(values) > 1 else 0.0
    return med, mad


def robust_z(value: float, history: list[float]) -> float | None:
    """相对历史的稳健 z 分数；样本 <5 或 MAD=0 时返回 None（不够判定）。"""
    if len(history) < 5:
        return None
    med, mad = median_mad(history)
    if mad <= 0:
        return None
    return 0.6745 * (value - med) / mad


def z_label(z: float | None, threshold: float = 2.5) -> str:
    if z is None:
        return "样本不足"
    if z >= threshold:
        return "异常偏高"
    if z <= -threshold:
        return "异常偏低"
    if abs(z) >= 1.5:
        return "偏离常态"
    return "正常波动"


def slope(values: list[float]) -> float:
    """最小二乘斜率（每天变化量），用于「趋势是往上还是往下」。"""
    n = len(values)
    if n < 2:
        return 0.0
    xs = list(range(n))
    mx, my = sum(xs) / n, sum(values) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, values)) / denom


def trend_label(values: list[float], eps: float = 0.002) -> str:
    """按斜率给趋势定性；eps 是「无变化」的死区。"""
    s = slope(values)
    if abs(s) < eps:
        return "平稳"
    return "上升" if s > 0 else "下降"
