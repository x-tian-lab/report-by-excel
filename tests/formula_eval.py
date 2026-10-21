# -*- coding: utf-8 -*-
"""极小的 Excel 公式求值器 —— 只覆盖模板里用到的形式：

    =D9/D4        =SUM(D4:N4)      =$O$9/$O$4
    =205+157      =SUM(E11:E17)    =(A1+B1)/2

用途：在没有 Excel / LibreOffice 的机器上验证「公式 + 输入区」组合能否算出正确结果。
"""

from __future__ import annotations

import re

CELL_RE = re.compile(r"\$?([A-Z]{1,3})\$?(\d+)")
RANGE_RE = re.compile(r"\$?([A-Z]{1,3})\$?(\d+):\$?([A-Z]{1,3})\$?(\d+)")
ALLOWED = set("0123456789.+-*/() ")


class FormulaError(ValueError):
    pass


def _numeric(value) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def _range_sum(ws, c1: str, r1: int, c2: str, r2: int, depth: int = 0) -> float:
    from openpyxl.utils import column_index_from_string

    start, end = column_index_from_string(c1), column_index_from_string(c2)
    total = 0.0
    for row in range(int(r1), int(r2) + 1):
        for col in range(start, end + 1):
            # 区间里可能又套着公式（如 E10=SUM(E11:E17)），要递归求值
            total += evaluate(ws, ws.cell(row, col).value, depth + 1) or 0.0
    return total


def evaluate(ws, expr, depth: int = 0) -> float | None:
    """求值一个以 '=' 开头的公式；不是公式或无法求值时返回 None。"""
    if depth > 8:
        raise FormulaError("公式嵌套过深 / 循环引用")
    if not isinstance(expr, str) or not expr.startswith("="):
        return _numeric(expr)
    body = expr[1:].strip().upper()

    # 1) 展开 SUM(范围) / SUM(单元格, 单元格)
    while True:
        m = re.search(r"SUM\(([^()]*)\)", body)
        if not m:
            break
        args = m.group(1)
        total = 0.0
        for piece in args.split(","):
            piece = piece.strip()
            rm = RANGE_RE.fullmatch(piece)
            if rm:
                total += _range_sum(ws, rm.group(1), rm.group(2),
                                    rm.group(3), rm.group(4), depth)
                continue
            cm = CELL_RE.fullmatch(piece)
            if cm:
                cell_value = ws[f"{cm.group(1)}{cm.group(2)}"].value
                total += evaluate(ws, cell_value, depth + 1) or 0.0
                continue
            total += _numeric(piece)
        body = body[:m.start()] + repr(total) + body[m.end():]

    # 2) 替换单个单元格引用
    def repl(match: re.Match) -> str:
        ref = f"{match.group(1)}{match.group(2)}"
        return repr(evaluate(ws, ws[ref].value, depth + 1) or 0.0)

    body = CELL_RE.sub(repl, body)

    # 3) 只允许四则运算
    if set(body) - ALLOWED:
        raise FormulaError(f"不支持的公式片段: {expr!r}")
    try:
        return float(eval(body, {"__builtins__": {}}, {}))  # noqa: S307 - 已限制字符集
    except ZeroDivisionError:
        return None
    except Exception as e:  # pragma: no cover
        raise FormulaError(f"求值失败 {expr!r}: {e}")


def evaluate_safe(ws, expr):
    """求值失败返回 None，不抛异常。"""
    try:
        return evaluate(ws, expr)
    except FormulaError:
        return None
