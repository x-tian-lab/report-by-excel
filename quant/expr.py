# -*- coding: utf-8 -*-
"""迷你表达式引擎 —— 借自 qlib 的 Expression Engine。

qlib 把因子写成一段字符串（``Ref($close, 1) / $close - 1``），解析成算子 DAG，
识别公共子表达式，按声明的时间窗口自动多取 ``N-1`` 段历史（``get_extended_window_size``），
再从缓存里取已经算过的节点。好处是：**指标不再藏在 Python 代码里**，能像文本一样
被审阅、被 diff、被版本管理，而且窗口边界是显式声明的，前视偏差没法偷偷混进来。

本层照搬这个思路，只保留监控场景用得到的算子：

* 逐元素：``+ - * / **``、一元负号；
* 滚动（窗口 ``[t-N+1, t]``，含当前点，样本不足照算 —— 与 qlib 的 ``min_periods=1`` 一致）：
  ``Mean / Std / Min / Max / Sum / Rank / ZScore / Slope``；
* 位移：``Ref(x, N)``，``N>0`` 取过去，``N<0`` 取未来（引擎允许，但日历层不允许，
  由 lookahead 自检兜底）。

实现上用 ``ast`` 白名单求值，不 ``eval`` 任意代码：只认常量、变量、四则运算和白名单算子。
"""

from __future__ import annotations

import ast
import math
import re
from typing import Callable

Series = list  # list[float | None]

_VAR_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


class ExprError(ValueError):
    pass


# ------------------------------------------------------------------ 工具
def _clean(values: Series) -> list[float]:
    return [v for v in values if v is not None and not (isinstance(v, float) and math.isnan(v))]


def _window(series: Series, i: int, n: int) -> list[float]:
    """``[i-n+1, i]`` 的窗口，丢掉空值；``min_periods=1`` 的语义。"""
    lo = max(0, i - n + 1)
    return _clean(series[lo:i + 1])


def _map(series: Series, fn: Callable[[float], float | None]) -> Series:
    return [None if v is None else fn(v) for v in series]


def _roll(series: Series, n: int, fn: Callable[[list[float]], float | None]) -> Series:
    n = int(n)
    if n < 1:
        raise ExprError(f"窗口长度必须是正整数，收到 {n}")
    out: Series = []
    for i in range(len(series)):
        win = _window(series, i, n)
        out.append(fn(win) if win else None)
    return out


def _div(a, b):
    if b == 0:
        return None
    return a / b


# ------------------------------------------------------------------ 算子
def _mean(x, n): return _roll(x, n, lambda w: sum(w) / len(w))


def _std(x, n):
    def f(w):
        if len(w) < 2:
            return None
        m = sum(w) / len(w)
        return math.sqrt(sum((v - m) ** 2 for v in w) / (len(w) - 1))
    return _roll(x, n, f)


def _min(x, n): return _roll(x, n, min)
def _max(x, n): return _roll(x, n, max)
def _sum(x, n): return _roll(x, n, sum)


def _rank(x, n):
    """当前值在窗口内的百分位（0~1），对应 qlib ``Rank(x, N)``。"""
    def f(w):
        last = w[-1]
        return sum(1 for v in w if v <= last) / len(w)
    return _roll(x, n, f)


def _zscore(x, n):
    def f(w):
        if len(w) < 3:
            return None
        m = sum(w) / len(w)
        sd = math.sqrt(sum((v - m) ** 2 for v in w) / (len(w) - 1))
        return None if sd == 0 else (w[-1] - m) / sd
    return _roll(x, n, f)


def _slope(x, n):
    """窗口内最小二乘斜率（每期变化量），对应 qlib ``Slope(x, N)``。"""
    def f(w):
        k = len(w)
        if k < 2:
            return None
        mx = (k - 1) / 2
        my = sum(w) / k
        den = sum((i - mx) ** 2 for i in range(k))
        return sum((i - mx) * (v - my) for i, v in enumerate(w)) / den if den else None
    return _roll(x, n, f)


def _ref(x, n):
    n = int(n)
    return [None] * n + list(x[:-n]) if n > 0 else (
        list(x[-n:]) + [None] * (-n) if n < 0 else list(x)
    )


def _abs(x): return _map(x, abs)


OPS: dict[str, Callable] = {
    "Mean": _mean, "Std": _std, "Min": _min, "Max": _max, "Sum": _sum,
    "Rank": _rank, "ZScore": _zscore, "Slope": _slope, "Ref": _ref, "Abs": _abs,
}


# ------------------------------------------------------------------ 求值
def _elem(a, b, fn):
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            raise ExprError(f"序列长度不一致：{len(a)} vs {len(b)}")
        return [None if (x is None or y is None) else fn(x, y) for x, y in zip(a, b)]
    if isinstance(a, list):
        return [None if x is None else fn(x, b) for x in a]
    if isinstance(b, list):
        return [None if y is None else fn(a, y) for y in b]
    return fn(a, b)


_BINOPS = {
    ast.Add: lambda a, b: _elem(a, b, lambda x, y: x + y),
    ast.Sub: lambda a, b: _elem(a, b, lambda x, y: x - y),
    ast.Mult: lambda a, b: _elem(a, b, lambda x, y: x * y),
    ast.Div: lambda a, b: _elem(a, b, _div),
    ast.Pow: lambda a, b: _elem(a, b, lambda x, y: x ** y),
}


def _eval(node, env: dict[str, Series]):
    if isinstance(node, ast.Expression):
        return _eval(node.body, env)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, bool)):
            return float(node.value)
        raise ExprError(f"不支持的常量：{node.value!r}")
    if isinstance(node, ast.Name):
        if node.id not in env:
            raise ExprError(f"未定义变量：${node.id}")
        return env[node.id]
    if isinstance(node, ast.BinOp):
        fn = _BINOPS.get(type(node.op))
        if fn is None:
            raise ExprError(f"不支持的运算符：{type(node.op).__name__}")
        return fn(_eval(node.left, env), _eval(node.right, env))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return _elem(-1.0, _eval(node.operand, env), lambda a, b: a * b)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.UAdd):
        return _eval(node.operand, env)
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in OPS:
            name = getattr(node.func, "id", "?")
            raise ExprError(f"未知算子：{name}（可用：{', '.join(sorted(OPS))}）")
        args = [_eval(a, env) for a in node.args]
        try:
            return OPS[node.func.id](*args)
        except TypeError as exc:
            raise ExprError(f"{node.func.id} 参数不对：{exc}") from exc
    raise ExprError(f"不支持的语法：{ast.dump(node)[:60]}")


def compile_expr(expr: str) -> ast.Expression:
    """把 ``$name`` 语法编译成 AST，顺便做一次语法检查。"""
    py = _VAR_RE.sub(lambda m: m.group(1), expr.strip())
    try:
        return ast.parse(py, mode="eval")
    except SyntaxError as exc:
        raise ExprError(f"表达式语法错误：{expr!r} → {exc.msg}") from exc


def dependencies(expr: str) -> set[str]:
    """表达式引用了哪些变量（用于拓扑排序）。"""
    return set(_VAR_RE.findall(expr))


def evaluate(expr: str, env: dict[str, Series]) -> Series:
    return _eval(compile_expr(expr), env)
