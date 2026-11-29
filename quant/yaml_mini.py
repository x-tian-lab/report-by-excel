# -*- coding: utf-8 -*-
"""YAML 子集解析器（零依赖）。

为什么不用 ``excelreport.engine.parse_yaml_subset``：那个模块在顶层 ``import pandas`` 和
``openpyxl``，本层刻意不依赖它们，所以自带一份更小的实现。

支持：映射、列表、``- key: value`` 形式的列表项、引号字符串、数字/布尔/null、行尾注释。
不支持：多行字符串（``|`` / ``>``）、锚点、流式写法 ``{a: 1}``。
配置文件里用不到，遇到了会抛 ``ValueError`` 而不是猜。
"""

from __future__ import annotations


def _strip_comment(line: str) -> str:
    out: list[str] = []
    quote = ""
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            continue
        if ch == "#":
            break
        out.append(ch)
    return "".join(out).rstrip()


def _scalar(text: str):
    text = text.strip()
    if not text:
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    low = text.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~", "none"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text


import re

_INLINE_MAP_RE = re.compile(r"^[^:'\"]+:(?:\s|$)")


def _is_seq_line(txt: str) -> bool:
    return txt == "-" or txt.startswith("- ")


def _map(lines: list[tuple[int, str]], i: int, indent: int):
    out: dict = {}
    while i < len(lines):
        ind, txt = lines[i]
        if ind != indent or _is_seq_line(txt):
            break
        if ":" not in txt:
            raise ValueError(f"第 {i + 1} 行不是 key: value：{txt!r}")
        key, _, rest = txt.partition(":")
        key = _scalar(key.strip())
        rest = rest.strip()
        if rest:
            out[key] = _scalar(rest)
            i += 1
            continue
        if i + 1 < len(lines) and lines[i + 1][0] > indent:
            val, i = _block(lines, i + 1, lines[i + 1][0])
            out[key] = val
        elif i + 1 < len(lines) and lines[i + 1][0] == indent and _is_seq_line(lines[i + 1][1]):
            val, i = _seq(lines, i + 1, indent)
            out[key] = val
        else:
            out[key] = None
            i += 1
    return out, i


def _seq(lines: list[tuple[int, str]], i: int, indent: int):
    out: list = []
    while i < len(lines):
        ind, txt = lines[i]
        if ind != indent or not _is_seq_line(txt):
            break
        rest = txt[2:].strip() if txt.startswith("- ") else ""
        if not rest:
            if i + 1 < len(lines) and lines[i + 1][0] > indent:
                val, i = _block(lines, i + 1, lines[i + 1][0])
                out.append(val)
            else:
                out.append(None)
                i += 1
            continue
        if _INLINE_MAP_RE.match(rest) and rest[0] not in "\"'":
            item_indent = indent + 2
            sub = [(item_indent, rest)]
            j = i + 1
            while j < len(lines) and lines[j][0] > indent:
                sub.append(lines[j])
                j += 1
            val, consumed = _map(sub, 0, item_indent)
            if consumed != len(sub):
                raise ValueError(f"列表项内缩进错位：{sub[consumed][1]!r}")
            out.append(val)
            i = j
        else:
            out.append(_scalar(rest))
            i += 1
    return out, i


def _block(lines: list[tuple[int, str]], i: int, indent: int):
    if _is_seq_line(lines[i][1]):
        return _seq(lines, i, indent)
    return _map(lines, i, indent)


def loads(text: str):
    lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        clean = _strip_comment(raw)
        if not clean.strip():
            continue
        if "\t" in clean[: len(clean) - len(clean.lstrip())]:
            raise ValueError("配置文件不要用 Tab 缩进")
        lines.append((len(clean) - len(clean.lstrip(" ")), clean.strip()))
    if not lines:
        return {}
    value, idx = _block(lines, 0, lines[0][0])
    if idx != len(lines):
        raise ValueError(f"缩进错位，无法继续解析：{lines[idx][1]!r}")
    return value
