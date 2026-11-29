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
_VAR_PREFIX = "__v_"
MAX_AST_NODES = 256
MAX_AST_DEPTH = 32


class ExprError(ValueError):
    pass


# ------------------------------------------------------------------ 工具
def _is_valid_num(v) -> bool:
    return v is not None and not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def _clean(values: Series) -> list[float]:
    return [float(v) for v in values if _is_valid_num(v)]


def _window(series: Series, i: int, n: int) -> list[float]:
    """``[i-n+1, i]`` 的窗口，丢掉空值；``min_periods=1`` 的语义。"""
    lo = max(0, i - n + 1)
    return _clean(series[lo:i + 1])


def _map(series: Series, fn: Callable[[float], float | None]) -> Series:
    return [None if not _is_valid_num(v) else fn(float(v)) for v in series]


def _roll(series: Series, n: int, fn: Callable[[list[float]], float | None]) -> Series:
    n = int(n)
    if n < 1:
        raise ExprError(f"窗口长度必须是正整数，收到 {n}")
    out: Series = []
    for i in range(len(series)):
        win = _window(series, i, n)
        val = fn(win) if win else None
        out.append(val if _is_valid_num(val) else None)
    return out


def _safe_num(val) -> float | None:
    if isinstance(val, complex) or not _is_valid_num(val):
        return None
    return float(val)


def _div(a, b):
    if b == 0:
        return None
    try:
        return _safe_num(a / b)
    except (OverflowError, ZeroDivisionError):
        return None


def _pow(a, b):
    try:
        # 负底数加非整数次幂在 Python 会变成 complex；这里统一判无定义返回 None
        if a < 0 and not float(b).is_integer():
            return None
        if abs(b) > 1000:
            return None
        return _safe_num(a ** b)
    except (OverflowError, ValueError, ZeroDivisionError):
        return None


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
    """当前值在窗口内的百分位（0~1），对应 qlib ``Rank(x, N)``；当前点缺测时返回 None。"""
    n = int(n)
    if n < 1:
        raise ExprError(f"窗口长度必须是正整数，收到 {n}")
    out: Series = []
    for i in range(len(x)):
        if not _is_valid_num(x[i]):
            out.append(None)
            continue
        win = _window(x, i, n)
        if not win:
            out.append(None)
            continue
        cur = float(x[i])
        out.append(sum(1 for v in win if v <= cur) / len(win))
    return out


def _zscore(x, n):
    n = int(n)
    if n < 1:
        raise ExprError(f"窗口长度必须是正整数，收到 {n}")
    out: Series = []
    for i in range(len(x)):
        if not _is_valid_num(x[i]):
            out.append(None)
            continue
        win = _window(x, i, n)
        if len(win) < 3:
            out.append(None)
            continue
        m = sum(win) / len(win)
        sd = math.sqrt(sum((v - m) ** 2 for v in win) / (len(win) - 1))
        out.append(None if sd == 0 else _safe_num((float(x[i]) - m) / sd))
    return out


def _slope(x, n):
    """窗口内最小二乘斜率（按真实时间索引，避免空值压缩横轴夸大斜率）。"""
    n = int(n)
    if n < 1:
        raise ExprError(f"窗口长度必须是正整数，收到 {n}")
    out: Series = []
    for i in range(len(x)):
        lo = max(0, i - n + 1)
        pts = [(j, float(x[j])) for j in range(lo, i + 1) if _is_valid_num(x[j])]
        if len(pts) < 2:
            out.append(None)
            continue
        k = len(pts)
        mx = sum(j for j, _ in pts) / k
        my = sum(v for _, v in pts) / k
        den = sum((j - mx) ** 2 for j, _ in pts)
        val = sum((j - mx) * (v - my) for j, v in pts) / den if den else None
        out.append(_safe_num(val))
    return out


def _ref(x, n):
    n = int(n)
    length = len(x)
    if n == 0:
        return list(x)
    if abs(n) >= length:
        return [None] * length
    if n > 0:
        return [None] * n + list(x[:-n])
    return list(x[-n:]) + [None] * (-n)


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
        return [None if (not _is_valid_num(x) or not _is_valid_num(y)) else _safe_num(fn(x, y))
                for x, y in zip(a, b)]
    if isinstance(a, list):
        if not _is_valid_num(b):
            return [None] * len(a)
        return [None if not _is_valid_num(x) else _safe_num(fn(x, b)) for x in a]
    if isinstance(b, list):
        if not _is_valid_num(a):
            return [None] * len(b)
        return [None if not _is_valid_num(y) else _safe_num(fn(a, y)) for y in b]
    if not _is_valid_num(a) or not _is_valid_num(b):
        return None
    return _safe_num(fn(a, b))


_BINOPS = {
    ast.Add: lambda a, b: _elem(a, b, lambda x, y: x + y),
    ast.Sub: lambda a, b: _elem(a, b, lambda x, y: x - y),
    ast.Mult: lambda a, b: _elem(a, b, lambda x, y: x * y),
    ast.Div: lambda a, b: _elem(a, b, _div),
    ast.Pow: lambda a, b: _elem(a, b, _pow),
}


def _validate_ast(tree: ast.AST) -> None:
    count = 0

    def walk(node: ast.AST, depth: int) -> None:
        nonlocal count
        count += 1
        if count > MAX_AST_NODES:
            raise ExprError(f"表达式过于复杂（节点数超过 {MAX_AST_NODES}）")
        if depth > MAX_AST_DEPTH:
            raise ExprError(f"表达式嵌套过深（超过 {MAX_AST_DEPTH} 层）")
        if isinstance(node, ast.Expression):
            walk(node.body, depth + 1)
            return
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float, bool)):
                return
            raise ExprError(f"不支持的常量：{node.value!r}")
        if isinstance(node, ast.Name):
            if not node.id.startswith(_VAR_PREFIX):
                raise ExprError(f"变量必须以 $ 开头：{node.id!r}")
            return
        if isinstance(node, ast.BinOp):
            if type(node.op) not in _BINOPS:
                raise ExprError(f"不支持的运算符：{type(node.op).__name__}")
            walk(node.left, depth + 1)
            walk(node.right, depth + 1)
            return
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            walk(node.operand, depth + 1)
            return
        if isinstance(node, ast.Call):
            if node.keywords:
                raise ExprError("算子不支持关键字参数")
            if not isinstance(node.func, ast.Name) or node.func.id not in OPS:
                name = getattr(node.func, "id", "?")
                raise ExprError(f"未知算子：{name}（可用：{', '.join(sorted(OPS))}）")
            for a in node.args:
                walk(a, depth + 1)
            return
        raise ExprError(f"不支持的语法：{ast.dump(node)[:60]}")

    walk(tree, 0)


def _eval(node, env: dict[str, Series]):
    if isinstance(node, ast.Expression):
        return _eval(node.body, env)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float, bool)):
            return float(node.value)
        raise ExprError(f"不支持的常量：{node.value!r}")
    if isinstance(node, ast.Name):
        if not node.id.startswith(_VAR_PREFIX):
            raise ExprError(f"变量必须以 $ 开头：{node.id!r}")
        var = node.id[len(_VAR_PREFIX):]
        if var not in env:
            raise ExprError(f"未定义变量：${var}")
        return env[var]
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
    """把 ``$name`` 语法编译成 AST，并强制白名单与 $ 前缀检查。"""
    py = _VAR_RE.sub(lambda m: f"{_VAR_PREFIX}{m.group(1)}", expr.strip())
    try:
        tree = ast.parse(py, mode="eval")
    except SyntaxError as exc:
        raise ExprError(f"表达式语法错误：{expr!r} → {exc.msg}") from exc
    _validate_ast(tree)
    return tree


def dependencies(expr: str) -> set[str]:
    """表达式引用了哪些变量（用于拓扑排序）。"""
    return set(_VAR_RE.findall(expr))


def evaluate(expr: str, env: dict[str, Series]) -> Series:
    return _eval(compile_expr(expr), env)
