#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按 Excel 模板汇总原始数据并生成日报 —— 单主控

流程：
    原始文件 → Ingest 读取 → Clean 清洗/映射 → Aggregate 聚合
             → Excel Writer 写入模板输入区 → Report 生成 Markdown 日报
             → QA 校验 → 成功移入「已处理」/ 失败移入「失败」

用法：
    python main.py --once                     # 扫描一次下载目录
    python main.py --watch --interval 300      # 常驻轮询（秒）
    python main.py --file "data/下载/x.xlsx"   # 处理指定文件
    python main.py --inspect "data/下载/x.xlsx"# 只体检不落盘
    python main.py --dry-run                   # 只算不写

依赖：pandas + openpyxl（PyYAML 可选，缺失时用内置解析器）
"""

from __future__ import annotations

import argparse
import functools
import logging
import math
import re
import shutil
import sys
import time
import traceback
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.utils import column_index_from_string

VERSION = "4.0.0"

_MAX_XLSX_ENTRIES = 2000
_MAX_XLSX_UNCOMPRESSED = 200 * 1024 * 1024  # 200 MB
_MAX_XLSX_RATIO = 100
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_UNSAFE_FILE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_CURRENCY_STRIP_RE = re.compile(r"(?:^[￥¥$€£']+|^(?:usd|cny|rmb|eur|gbp)\s*|[,，\s\u00a0\u200b\ufeff]+)", re.I)


def _now(cfg: dict | None = None) -> datetime:
    """按 app.timezone（默认 Asia/Shanghai）取当前时间。"""
    tz_name = str(((cfg or {}).get("app") or {}).get("timezone") or "Asia/Shanghai")
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tz_name)).replace(tzinfo=None)
    except Exception:
        if tz_name in ("Asia/Shanghai", "Asia/Chongqing", "Asia/Harbin", "PRC", "UTC+8"):
            return datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None)
        return datetime.now()


def _safe_filename_part(text: Any, fallback: str = "report") -> str:
    s = _UNSAFE_FILE_RE.sub("_", str(text or "").strip()).strip(". ")
    if not s or s in (".", "..") or ".." in s:
        return fallback
    return s


def _safe_stamp(stamp: str) -> str:
    s = str(stamp or "").strip()
    if not re.fullmatch(r"[0-9A-Za-z_-]{4,24}", s) or ".." in s:
        raise ConfigError(f"非法日期戳（含路径字符）: {stamp!r}")
    return s


def _sanitize_excel_cell(value: Any) -> Any:
    """防御 Excel 公式注入：外部文本以 =/+/-/@/\\t/\\r 开头时前置单引号强制文本化。"""
    if not isinstance(value, str) or not value:
        return value
    stripped = value.lstrip(" \u00a0\u200b\ufeff")
    if value[0] in _FORMULA_PREFIXES or (stripped and stripped[0] in _FORMULA_PREFIXES):
        return "'" + value
    return value


def _validate_xlsx(path: Path) -> None:
    """读取 .xlsx 前做压缩炸弹与 XXE/DTD 实体检查。"""
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        return
    if not zipfile.is_zipfile(path):
        return
    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_XLSX_ENTRIES:
                raise ValueError(f"Excel 压缩条目过多（{len(infos)} > {_MAX_XLSX_ENTRIES}）")
            total = 0
            for info in infos:
                if info.file_size < 0:
                    raise ValueError("Excel 压缩头非法")
                total += info.file_size
                if total > _MAX_XLSX_UNCOMPRESSED:
                    raise ValueError(f"Excel 解压体积超限（>{_MAX_XLSX_UNCOMPRESSED // (1024 * 1024)}MB）")
                if info.file_size > 1024 * 1024 and info.compress_size > 0:
                    if info.file_size / info.compress_size > _MAX_XLSX_RATIO:
                        raise ValueError(f"Excel 疑似压缩炸弹: {info.filename}")
                if info.filename.lower().endswith((".xml", ".rels")):
                    head = zf.read(info)[:8192]
                    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
                        raise ValueError(f"Excel XML 含不允许的 DTD/ENTITY 声明: {info.filename}")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Excel 文件损坏: {exc}") from exc


def _parse_numeric_scalar(value: Any) -> float | None:
    """把带千分位/货币符号/前导撇号/不可见字符的数值文本转有限浮点。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    s = str(value).strip()
    if not s:
        return None
    cleaned = _CURRENCY_STRIP_RE.sub("", s)
    if not cleaned:
        return None
    try:
        num = float(cleaned)
    except ValueError:
        return None
    return num if math.isfinite(num) else None

# 模板里「原因分组」的默认标签；可在 config.yaml 的 excel.group_labels 覆盖
DEFAULT_GROUP_LABELS: tuple[str, ...] = ()
# 分组里没有对应原因行时，退到哪个子行
DEFAULT_FALLBACK_CHILDREN = ("其他问题", "其他", "其他分类")
# 模板里锚点行的默认标签（excel.labels 可覆盖）
#   每个 key 是一个候选列表，任一条目命中即可；条目本身可以是字符串（子串匹配）
#   或字符串列表（要求全部子串都出现）
DEFAULT_LABELS = {
    "date": [["日期"], ["date"]],
    "volume": ["总量", "合计", "total"],
    "pass": ["通过"],
    "fail": ["不通过"],
    "optimize": ["待定", "待处理", "pending"],
}

# 展示用词：报告/告警里怎么称呼这些角色。换行业只改 report.roles
DEFAULT_ROLES = {
    "date": "数据日期",
    "volume": "总量",
    "pass": "通过",
    "fail": "不通过",
    "optimize": "待定",
    "blank": "未处理",
    "id": "记录ID",
    "unit": "条",
}


def roles(cfg: dict) -> dict[str, str]:
    """取展示用词：report.roles 覆盖默认值。"""
    out = dict(DEFAULT_ROLES)
    got = (cfg.get("report") or {}).get("roles") or {}
    if isinstance(got, dict):
        for k, v in got.items():
            if v not in (None, ""):
                out[str(k)] = str(v)
    return out
STD_KEYS = ("call_id", "task_desc", "task_type", "result", "category",
            "reason1", "reason2", "note", "review", "review_note", "date_col")
BOX_WIDTH = 78


# =============================================================================
# 0. 配置加载
# =============================================================================
class ConfigError(RuntimeError):
    """配置或模板结构不符合约定。"""


def _strip_comment(line: str) -> str:
    out: list[str] = []
    quote: str | None = None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def _to_scalar(tok: str) -> Any:
    tok = tok.strip()
    if tok == "":
        return None
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "'\"":
        body = tok[1:-1]
        if tok[0] == '"':
            body = body.replace("\\\\", "\\").replace('\\"', '"')
        return body
    low = tok.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    if low in ("null", "~", "none"):
        return None
    if tok.startswith("[") and tok.endswith("]"):
        inner = tok[1:-1].strip()
        return [] if not inner else [_to_scalar(p) for p in inner.split(",")]
    if tok == "{}":
        return {}
    if tok.startswith("{") and tok.endswith("}"):
        out: dict[str, Any] = {}
        inner = tok[1:-1].strip()
        for piece in inner.split(","):
            if ":" not in piece:
                continue
            k, _, v = piece.partition(":")
            out[str(_to_scalar(k.strip()))] = _to_scalar(v.strip())
        return out
    for cast in (int, float):
        try:
            return cast(tok)
        except ValueError:
            continue
    return tok


def _parse_list(tokens: list, i: int, indent: int):
    out: list[Any] = []
    while i < len(tokens) and tokens[i][0] == indent and tokens[i][1].startswith("- "):
        text = tokens[i][1][2:].strip()
        if ":" in text and not text.startswith(("'", '"')):
            sub = [(indent + 2, text, tokens[i][2])]
            i += 1
            while i < len(tokens) and tokens[i][0] > indent:
                sub.append(tokens[i])
                i += 1
            value, _ = _parse_map(sub, 0, indent + 2)
            out.append(value)
        else:
            out.append(_to_scalar(text))
            i += 1
    return out, i


def _parse_map(tokens: list, i: int, indent: int):
    out: dict[str, Any] = {}
    while i < len(tokens):
        ind, text, lineno = tokens[i]
        if ind != indent:
            break
        if text.startswith("- "):
            break
        if ":" not in text:
            raise ConfigError(f"配置第 {lineno} 行缺少冒号: {text!r}")
        key_text, _, rest = text.partition(":")
        key = key_text.strip().strip("'\"")
        rest = rest.strip()
        i += 1
        if rest:
            out[key] = _to_scalar(rest)
        elif i < len(tokens) and tokens[i][0] > indent:
            out[key], i = _parse_node(tokens, i, tokens[i][0])
        elif i < len(tokens) and tokens[i][0] == indent and tokens[i][1].startswith("- "):
            out[key], i = _parse_list(tokens, i, indent)
        else:
            out[key] = None
    return out, i


def _parse_node(tokens: list, i: int, indent: int):
    if tokens[i][1].startswith("- "):
        return _parse_list(tokens, i, indent)
    return _parse_map(tokens, i, indent)


def dump_yaml_subset(data: Any, indent: int = 0, _sort: bool = False) -> str:
    """把（我们只用的那部分）结构写成 YAML，供 --scan / --wizard 生成配置。

    支持：map / list / 标量。列表里如果元素全是标量，写成 `- x`；
    元素是 map 时写 `- key: v` 再缩进后续键。
    """
    pad = " " * indent
    lines: list[str] = []

    def scalar(v: Any) -> str:
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, (int, float)):
            return str(v)
        s = str(v)
        if s == "" or re.search(r"[:#\[\]{}&*!|>'\"%@`]", s) or s.strip() != s:
            return "'" + s.replace("'", "''") + "'"
        if s.lower() in ("true", "false", "null", "yes", "no", "on", "off"):
            return f"'{s}'"
        return s

    if isinstance(data, dict):
        items = sorted(data.items()) if _sort else data.items()
        for k, v in items:
            if isinstance(v, dict):
                if not v:
                    lines.append(f"{pad}{k}: {{}}")
                else:
                    lines.append(f"{pad}{k}:")
                    lines.append(dump_yaml_subset(v, indent + 2, _sort))
            elif isinstance(v, list):
                if not v:
                    lines.append(f"{pad}{k}: []")
                else:
                    lines.append(f"{pad}{k}:")
                    lines.append(dump_yaml_subset(v, indent + 2, _sort))
            else:
                lines.append(f"{pad}{k}: {scalar(v)}")
        return "\n".join(line for line in lines if line != "")
    if isinstance(data, list):
        for v in data:
            if isinstance(v, dict):
                sub = dump_yaml_subset(v, indent + 2, _sort).splitlines()
                if not sub:
                    continue
                first = sub[0].lstrip()
                lines.append(f"{pad}- {first}")
                lines.extend(sub[1:])
            elif isinstance(v, list):
                inner = ", ".join(scalar(x) for x in v)
                lines.append(f"{pad}- [{inner}]")
            else:
                lines.append(f"{pad}- {scalar(v)}")
        return "\n".join(lines)
    return f"{pad}{scalar(data)}"


def parse_yaml_subset(text: str) -> dict:
    """内置的 YAML 子集解析器（无 PyYAML 时兜底）。

    支持：嵌套映射、列表（含「- key: value」字典项）、引号字符串、
    布尔/数字/null、行尾注释。
    """
    tokens: list[tuple[int, str, int]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = _strip_comment(line)
        if not stripped.strip():
            continue
        indent = len(stripped) - len(stripped.lstrip(" "))
        tokens.append((indent, stripped.strip(), lineno))
    if not tokens:
        return {}
    value, idx = _parse_node(tokens, 0, tokens[0][0])
    if idx != len(tokens):
        raise ConfigError(
            f"配置第 {tokens[idx][2]} 行缩进无法解析: {tokens[idx][1]!r}"
        )
    return value


def load_config(path) -> dict:
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"配置文件不存在: {path}")
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        cfg = yaml.safe_load(text) or {}
    except ImportError:
        cfg = parse_yaml_subset(text)
    if not isinstance(cfg, dict):
        raise ConfigError("配置文件顶层必须是映射")
    for section in ("paths", "excel", "ingest", "project", "qa", "report"):
        if section not in cfg:
            raise ConfigError(f"配置缺少必需段落: {section}")
    return cfg


def resolve_paths(cfg: dict, base: Path) -> dict[str, Path]:
    out: dict[str, Path] = {}
    required = ("download_dir", "processed_dir", "failed_dir", "template_excel",
                "output_dir", "log_dir", "backup_dir", "report_dir")
    for key in required:
        raw = cfg["paths"].get(key)
        if not raw:
            raise ConfigError(f"paths.{key} 未配置")
        p = Path(str(raw))
        out[key] = p if p.is_absolute() else (base / p)
    return out


# =============================================================================
# 1. 通用小工具
# =============================================================================
def norm(text: Any) -> str:
    """标签/取值的归一化：去不可见字符与空白 + 转小写。

    大小写必须忽略：真实导出里同一个状态会写成 Ok / OK / ok、Pass / PASS、
    Fully Paid / fully paid。之前只去空格不折大小写，导致这类数据整列被判成
    「无法识别」（基准测试在 1000 个数据集上把这个问题放大了出来）。
    """
    import unicodedata

    s = unicodedata.normalize("NFKC", str(text if text is not None else ""))
    s = re.sub(r"[\s\u00a0\u200b\u200c\u200d\ufeff]+", "", s)
    return s.casefold()


def split_multi(value: Any, separators: str = r"[,，、;；|/]") -> list[str]:
    if value is None:
        return []
    cleaned = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(value))
    return [p.strip() for p in re.split(separators, cleaned) if p.strip()]


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"app_{datetime.now():%Y%m%d}.log"
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    root.addHandler(fh)
    root.addHandler(sh)


def backup_file(path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    dst = backup_dir / f"{path.stem}_{datetime.now():%Y%m%d_%H%M%S}{path.suffix}"
    shutil.copy2(path, dst)
    return dst


def human_delta(days: int) -> str:
    return f"{days} 天" if days >= 0 else f"{-days} 天(未来)"


# =============================================================================
# 2. 模板结构识别
# =============================================================================
@dataclass
class Group:
    """一个原因分组（如「分类一」）及其子行。"""

    label: str
    row: int
    children: dict[str, int] = field(default_factory=dict)
    fallback_row: int | None = None

    def child_label(self, row: int) -> str | None:
        for label, r in self.children.items():
            if r == row:
                return label
        return None


@dataclass
class Layout:
    sheet: str
    header_row: int
    project_cols: dict[str, int]
    date_row: int
    volume_row: int
    pass_row: int
    fail_row: int
    optimize_row: int
    fail_groups: list[Group]
    opt_groups: list[Group]

    def describe(self) -> str:
        def gtxt(groups):
            return ", ".join(
                f"{g.label}@{g.row}[{len(g.children)}项]" for g in groups
            ) or "无"
        return (
            f"sheet={self.sheet} 项目列={len(self.project_cols)} "
            f"日期行={self.date_row} 量行={self.volume_row} "
            f"通过行={self.pass_row} 不通过行={self.fail_row} "
            f"待定行={self.optimize_row}\n"
            f"    不通过分组: {gtxt(self.fail_groups)}\n"
            f"    待定分组: {gtxt(self.opt_groups)}"
        )


def _spec_parts(spec: Any) -> list[str]:
    """把一条标签规则拆成「必须同时出现」的若干子串。"""
    if isinstance(spec, (list, tuple)):
        return [str(x) for x in spec]
    return [str(spec)]


def _label_hit(text: str, specs: list) -> bool:
    for spec in specs:
        parts = _spec_parts(spec)
        if parts and all(norm(p) in text for p in parts):
            return True
    return False


def _label_exact(text: str, specs: list) -> bool:
    for spec in specs:
        parts = _spec_parts(spec)
        if len(parts) == 1 and norm(parts[0]) == text:
            return True
    return False


def _build_groups(ws, b_rows: list[tuple[int, str]], max_row: int,
                  group_labels: tuple[str, ...] = DEFAULT_GROUP_LABELS,
                  child_col: int = 3,
                  fallback_children: tuple[str, ...] = DEFAULT_FALLBACK_CHILDREN
                  ) -> list[Group]:
    groups: list[Group] = []
    wanted_groups = {norm(x) for x in group_labels}
    for idx, (row, label) in enumerate(b_rows):
        if label not in wanted_groups:
            continue
        nxt = b_rows[idx + 1][0] if idx + 1 < len(b_rows) else max_row + 1
        children: dict[str, int] = {}
        for r in range(row + 1, nxt):
            cv = ws.cell(r, child_col).value
            if cv is not None and str(cv).strip():
                children[str(cv).strip()] = r
        fallback = None
        for wanted in fallback_children:
            for cl, cr in children.items():
                if norm(cl) == norm(wanted):
                    fallback = cr
                    break
            if fallback:
                break
        if fallback is None and children:
            fallback = children[max(children, key=lambda k: children[k])]
        groups.append(Group(label=label, row=row, children=children,
                            fallback_row=fallback))
    return groups


def resolve_layout(wb, cfg: dict) -> Layout:
    """从模板里认出：项目列、各锚点行、不通过/待优化的原因分组。"""
    ecfg = cfg["excel"]
    sheet = ecfg.get("stat_sheet", "统计")
    if sheet not in wb.sheetnames:
        raise ConfigError(f"模板缺少 sheet「{sheet}」，现有: {wb.sheetnames}")
    ws = wb[sheet]
    header_row = int(ecfg.get("header_row", 2))
    first = column_index_from_string(ecfg.get("project_first_col", "D"))
    last_raw = ecfg.get("project_last_col")
    label_col = column_index_from_string(ecfg.get("label_col", "B"))
    child_col = column_index_from_string(ecfg.get("child_label_col", "C"))
    group_labels = tuple(ecfg.get("group_labels") or DEFAULT_GROUP_LABELS)
    fallback_children = tuple(ecfg.get("fallback_child_labels")
                              or DEFAULT_FALLBACK_CHILDREN)
    labels = dict(DEFAULT_LABELS)
    labels.update(ecfg.get("labels") or {})
    # 表头里这些不是项目（总计/合计列），自动探测项目列范围时跳过
    non_project = {norm(x) for x in
                   (ecfg.get("non_project_headers")
                    or ["总计", "合计", "小计", "总数", "Total", "Sum"])}

    project_cols: dict[str, int] = {}
    if last_raw:
        last = column_index_from_string(str(last_raw))
        for c in range(first, last + 1):
            v = ws.cell(header_row, c).value
            if v is not None and str(v).strip():
                project_cols[str(v).strip()] = c
    else:
        # 未配置 project_last_col：从 first 开始向后扫，遇到第一个空表头或
        # 「总计」这类非项目列就停 —— 模板加列后不用改配置
        c = first
        while c <= ws.max_column:
            v = ws.cell(header_row, c).value
            txt = str(v).strip() if v is not None else ""
            if not txt or norm(txt) in non_project:
                break
            project_cols[txt] = c
            c += 1
    if not project_cols:
        raise ConfigError(f"模板第 {header_row} 行没读到项目名")

    b_rows: list[tuple[int, str]] = []
    for r in range(header_row + 1, ws.max_row + 1):
        b = ws.cell(r, label_col).value
        if b is not None and str(b).strip():
            b_rows.append((r, norm(b)))

    def find(key: str, what: str) -> int:
        specs = labels.get(key) or []
        if isinstance(specs, str):
            specs = [specs]
        # 先找完全相等的（避免「不通过」被「通过」的模糊匹配抢走）
        for r, t in b_rows:
            if _label_exact(t, specs):
                return r
        for r, t in b_rows:
            if _label_hit(t, specs):
                return r
        raise ConfigError(
            f"模板里找不到「{what}」这一行（excel.labels.{key} = {specs}），"
            f"请用 --init 生成配置或手工调整")

    date_row = find("date", "数据日期行")
    volume_row = find("volume", "总量行")
    pass_row = find("pass", "通过")
    fail_row = find("fail", "不通过")
    optimize_row = find("optimize", "待定行")

    groups = _build_groups(ws, b_rows, ws.max_row, group_labels,
                           child_col, fallback_children)
    fail_groups = [g for g in groups if fail_row < g.row < optimize_row]
    opt_groups = [g for g in groups if g.row > optimize_row]
    if not fail_groups:
        raise ConfigError(
            f"没找到原因分组：excel.group_labels={list(group_labels)} 在模板里没有对应行"
            f"（excel.group_labels = {list(group_labels)}）")
    return Layout(sheet=sheet, header_row=header_row, project_cols=project_cols,
                  date_row=date_row, volume_row=volume_row, pass_row=pass_row,
                  fail_row=fail_row, optimize_row=optimize_row,
                  fail_groups=fail_groups, opt_groups=opt_groups)


# =============================================================================
# 3. Ingest：读取原始文件
# =============================================================================
def _col_candidates(cfg: dict, key: str) -> list[str]:
    cols = cfg["ingest"].get("columns", {})
    src_key = "date" if key == "date_col" else key
    return [str(x).strip() for x in cols.get(src_key, [])]


def _match_column(columns: list[str], candidates: list[str]) -> str | None:
    exact = {norm(c): c for c in columns}
    for cand in candidates:
        if norm(cand) in exact:
            return exact[norm(cand)]
    for cand in candidates:
        nc = norm(cand)
        if not nc:
            continue
        for col in columns:
            if nc in norm(col):
                return col
    return None


def _unique_columns(names: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    out: list[str] = []
    for name in names:
        key = str(name).strip()
        if key in seen:
            seen[key] += 1
            out.append(f"{key}__{seen[key]}")
        else:
            seen[key] = 1
            out.append(key)
    return out


def _detect_header_row(raw: pd.DataFrame, wanted: set[str], scan: int) -> int | None:
    for i in range(min(len(raw), scan)):
        vals = [norm(x) for x in raw.iloc[i].tolist()
                if x is not None and str(x).strip()]
        for v in vals:
            if v in wanted:
                return i
            # 子串也算：数据源把「结果」写成「结果状态」时仍要能认出表头
            if len(v) >= 2 and any(w and (w in v or v in w) for w in wanted if len(w) >= 2):
                return i
    return None


def _csv_width(line: str) -> int:
    """粗算一行有几个字段（逗号数 + 1，忽略空行）。"""
    if not line.strip():
        return 0
    return line.count(",") + 1


def _read_csv_raw(path: Path) -> pd.DataFrame:
    last: Exception | None = None
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return pd.read_csv(path, header=None, dtype=str,
                               keep_default_na=False, encoding=enc)
        except UnicodeDecodeError as e:
            last = e
        except pd.errors.EmptyDataError:
            raise ValueError("CSV 是空文件")
        except pd.errors.ParserError:
            # 导出文件常带标题行/小计行，列数不齐会让 C 解析器直接失败。
            # 手工找数据区起点：取「字段数众数」的第一行，前面的一律当标题跳过。
            try:
                lines = path.read_text(encoding=enc, errors="replace").splitlines()
                widths = [_csv_width(ln) for ln in lines]
                real = [w for w in widths if w > 1]
                if not real:
                    raise ValueError("CSV 看起来没有多列数据")
                modal = max(set(real), key=real.count)
                skip = next((i for i, w in enumerate(widths) if w == modal), 0)
                return pd.read_csv(path, header=None, dtype=str,
                                   keep_default_na=False, encoding=enc,
                                   skiprows=skip, engine="python",
                                   on_bad_lines="skip")
            except UnicodeDecodeError as e:
                last = e
    raise ValueError(f"CSV 编码无法识别: {last}")


def read_source_file(path: Path, cfg: dict) -> tuple[pd.DataFrame, list[str]]:
    """读入一个原始文件，返回（带表头的原始 DataFrame，用到的 sheet 名）。"""
    scan = int(cfg["ingest"].get("header_scan_rows", 8))
    from .fields import FIELD_ALIASES

    # 表头识别不只看 config 候选，也要看字段字典的别名 ——
    # 否则数据源把「结果」写成「结果状态」时，整个文件会被判为无法识别。
    wanted = {norm(x) for x in
              _col_candidates(cfg, "result") + _col_candidates(cfg, "task_desc")
              + FIELD_ALIASES.get("result", []) + FIELD_ALIASES.get("task_desc", [])}
    frames: list[pd.DataFrame] = []
    used: list[str] = []

    if path.suffix.lower() == ".csv":
        raw = _read_csv_raw(path)
        hdr = _detect_header_row(raw, wanted, scan)
        if hdr is None:
            raise ValueError("CSV 找不到表头行：ingest.columns 里的结果列/说明列都没匹配上")
        raw.columns = _unique_columns([str(x) for x in raw.iloc[hdr]])
        frames.append(raw.iloc[hdr + 1:].reset_index(drop=True))
        used.append("csv")
    else:
        _validate_xlsx(path)
        try:
            xls = pd.ExcelFile(path)
        except Exception as e:
            raise ValueError(f"无法打开 Excel: {e}")
        try:
            only_sheet = cfg.get("ingest", {}).get("_sheet")
            sheet_names = [only_sheet] if (only_sheet and only_sheet in xls.sheet_names) else xls.sheet_names
            for sheet in sheet_names:
                raw = xls.parse(sheet, header=None, dtype=str, keep_default_na=False)
                if raw.empty:
                    continue
                hdr = _detect_header_row(raw, wanted, scan)
                if hdr is None:
                    continue
                raw.columns = _unique_columns([str(x) for x in raw.iloc[hdr]])
                body = raw.iloc[hdr + 1:].reset_index(drop=True)
                if body.empty:
                    continue
                frames.append(body)
                used.append(sheet)
        finally:
            # 必须显式释放：否则 Windows 上文件被占用，后续「移动到已处理」会 PermissionError
            xls.close()
    if not frames:
        raise ValueError("文件里没有可识别的数据表：ingest.columns.result 一个都没匹配上")
    return pd.concat(frames, ignore_index=True, sort=False), used


def standardize(df: pd.DataFrame, cfg: dict) -> tuple[pd.DataFrame, dict[str, str]]:
    """把原始列名映射到标准角色。

    先用内置字段字典（字段.py：覆盖 Olist / Shopify / GA4 / 数仓 dt·ds / 中文表头等
    公开惯例，归一化后精确·正则·相似度三级匹配），再用 config 的 ingest.columns.*
    作为「自定义别名」补充（它们排在字典别名之前，优先命中私有字段）。
    """
    from .fields import FIELD_ALIASES, FIELD_PATTERNS, _normalize_tokens, normalize_column, resolve_fields

    columns = [str(c) for c in df.columns]
    overrides = {k: _col_candidates(cfg, k) for k in STD_KEYS}
    resolved = resolve_fields(columns, overrides)

    mapping: dict[str, str] = {}
    for key in STD_KEYS:
        info = resolved.get(key)
        if info and info["column"] not in mapping:
            mapping[info["column"]] = key

    # 实体键重选仅在「未被用户显式配置」且「仅靠弱启发式命中」时触发，
    # 绝不覆写用户显式指定的 call_id（消息级明细表天然需要按低唯一度的 call_id 去重），
    # 也不挤占已被映射成其它语义角色的列。
    cur = next((c for c, r in mapping.items() if r == "call_id"), None)
    cur_info = resolved.get("call_id") or {}
    explicit_id_norms = {normalize_column(a) for a in overrides.get("call_id", []) if a}
    is_explicit_id = (
        cur is not None and (
            normalize_column(cur) in explicit_id_norms
            or (explicit_id_norms and cur_info.get("matched") in overrides.get("call_id", []))
        )
    )
    is_weak_match = cur_info.get("how") in ("pattern", "contains", "fuzzy")
    if cur is not None and len(df) and not is_explicit_id and is_weak_match:
        def _uniq(col: str) -> float:
            try:
                return float(df[col].nunique(dropna=True)) / max(len(df), 1)
            except Exception:
                return 0.0

        if _uniq(cur) < 0.9:
            keys = {normalize_column(a) for a in FIELD_ALIASES.get("call_id", [])}
            rxs = [re.compile(p) for p in FIELD_PATTERNS.get("call_id", [])]
            cands = [
                c for c in df.columns
                if c not in mapping
                and (normalize_column(c) in keys or any(r.search(_normalize_tokens(c)) for r in rxs))
            ]
            alt = max(cands, key=_uniq, default=None)
            if alt and alt != cur and _uniq(alt) > _uniq(cur):
                logging.info("      实体键改用更唯一的列: %s（唯一度 %.0f%% → %.0f%%）",
                             alt, _uniq(cur) * 100, _uniq(alt) * 100)
                mapping.pop(cur, None)
                mapping[alt] = "call_id"

    out = pd.DataFrame(index=df.index)
    for src, dst in mapping.items():
        out[dst] = df[src]
    for key in STD_KEYS:
        if key not in out.columns:
            out[key] = ""

    # 度量用到的列（quantify.measures.*.expr）：
    # count_distinct 保留原始文本，其余聚合剥离千分位/货币符号后转有限浮点。
    specs = (cfg.get("quantify") or {}).get("measures") or {}
    if isinstance(specs, dict):
        for bucket, spec in specs.items():
            if not isinstance(spec, dict):
                continue
            expr = spec.get("expr")
            if not expr:
                continue
            agg_mode = str(spec.get("agg", "count")).strip().lower()
            want = normalize_column(expr)
            hit = next((c for c in df.columns if normalize_column(c) == want), None)
            if hit is None:
                hit = next((c for c in df.columns if want and want in normalize_column(c)), None)
            if hit is None:
                out[f"measure_{bucket}"] = "" if agg_mode in ("count_distinct", "countdistinct") else pd.NA
            elif agg_mode in ("count_distinct", "countdistinct"):
                out[f"measure_{bucket}"] = df[hit].map(
                    lambda v: re.sub(r"[\u200b\u200c\u200d\ufeff]", "", str(v)).strip()
                    if v is not None and not (isinstance(v, float) and pd.isna(v)) else ""
                )
            else:
                out[f"measure_{bucket}"] = df[hit].map(_parse_numeric_scalar)
    return out, mapping


def explain_columns(columns: list[str], cfg: dict) -> str:
    """给 --inspect / --scan 用：说明每个角色是怎么从列名认出来的。"""
    from .fields import describe_resolution, resolve_fields

    overrides = {k: _col_candidates(cfg, k) for k in STD_KEYS}
    return describe_resolution(resolve_fields(columns, overrides))


# =============================================================================
# 4. Clean：结果/项目/原因/日期标准化
# =============================================================================
RESULT_LABELS = {"pass": "通过", "fail": "不通过", "optimize": "待定",
                 "blank": "空白", "unknown": "未知"}


def build_result_mapper(cfg: dict):
    ing = cfg["ingest"]
    pass_set = {norm(x) for x in ing.get("result_pass", [])}
    fail_set = {norm(x) for x in ing.get("result_fail", [])}
    opt_set = {norm(x) for x in ing.get("result_optimize", [])}
    blank_set = {norm(x) for x in ing.get("result_blank", [])}

    def mapper(value: Any) -> str:
        t = norm(value)
        if not t:
            return "blank"
        if t in pass_set:
            return "pass"
        if t in fail_set:
            return "fail"
        if t in opt_set:
            return "optimize"
        if t in blank_set:
            return "blank"
        # 子串兜底禁用单字/短 ASCII 候选（防止 "n"/"y"/"是"/"否" 误判 pending/cancelled/不是）
        for value_set, name in ((opt_set, "optimize"), (fail_set, "fail"),
                                (pass_set, "pass"), (blank_set, "blank")):
            for cand in value_set:
                if not cand:
                    continue
                min_len = 3 if cand.isascii() else 2
                if len(cand) >= min_len and cand in t:
                    return name
        return "unknown"

    return mapper


def build_project_resolver(cfg: dict):
    rules = []
    for item in cfg.get("project", {}).get("rules", []):
        pattern = item.get("pattern")
        project = item.get("project")
        if not pattern or not project:
            continue
        try:
            rules.append((re.compile(str(pattern)), str(project)))
        except re.error as e:
            raise ConfigError(f"project.rules 正则非法 {pattern!r}: {e}")

    def resolver(row: dict) -> tuple[str | None, str]:
        for field_key in ("task_desc", "task_type"):
            text = str(row.get(field_key) or "").strip()
            if not text:
                continue
            for rx, project in rules:
                if rx.search(text):
                    return project, field_key
        return None, ""

    return resolver


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


@functools.lru_cache(maxsize=64)
def _compile_date_patterns(spec_key: tuple[tuple[str, str], ...]) -> tuple[tuple[re.Pattern, str], ...]:
    compiled: list[tuple[re.Pattern, str]] = []
    for pat, kind in spec_key:
        try:
            compiled.append((re.compile(pat), kind))
        except re.error as e:
            raise ConfigError(f"date.patterns 正则非法: {e}")
    return tuple(compiled)


def parse_dates_from_text(text: Any, cfg: dict, default_year: int | None) -> list[date]:
    """从文本里抽出日期，可能返回 2 个（区间写法如 通话日期261014-15）。"""
    text = str(text or "")
    if not text.strip():
        return []
    raw_items = cfg.get("date", {}).get("patterns", [])
    spec_key = tuple(
        (str(item.get("pattern")), str(item.get("kind", "yymmdd")))
        for item in raw_items if item.get("pattern")
    )
    if default_year is None:
        cfg_year = (cfg.get("date") or {}).get("default_year")
        if cfg_year not in (None, ""):
            try:
                default_year = int(cfg_year)
            except (TypeError, ValueError):
                default_year = None
    for rx, kind in _compile_date_patterns(spec_key):
        m = rx.search(text)
        if not m:
            continue
        groups = m.groups()
        try:
            if kind == "yymmdd_range":
                s = groups[0]
                year, month = 2000 + int(s[:2]), int(s[2:4])
                first = _safe_date(year, month, int(s[4:6]))
                end_day = int(groups[1])
                # 「261014-15」是 10/14~10/15；「261030-02」跨月，按结束日<起始日推断下个月
                end = _safe_date(year, month, end_day) if end_day >= int(s[4:6]) else None
                if end is None:
                    end = _safe_date(year + (month == 12), (month % 12) + 1, end_day)
                return [d for d in (first, end) if d]
            if kind == "yymmdd":
                s = groups[0]
                d = _safe_date(2000 + int(s[:2]), int(s[2:4]), int(s[4:6]))
                return [d] if d else []
            if kind == "yyyymmdd":
                s = groups[0]
                d = _safe_date(int(s[:4]), int(s[4:6]), int(s[6:8]))
                return [d] if d else []
            if kind == "ymd":
                d = _safe_date(int(groups[0]), int(groups[1]), int(groups[2]))
                return [d] if d else []
            if kind in ("md", "mdy"):
                year = default_year or _now(cfg).year
                d = _safe_date(year, int(groups[0]), int(groups[1]))
                return [d] if d else []
        except (ValueError, IndexError, TypeError):
            continue
    return []


def format_date_range(first: date | None, last: date | None) -> str | None:
    """输出 2026/10/14、2026/10/14-15、2026/10/14-11/2 这样的文本。"""
    if first is None:
        return None
    if last is None or last == first:
        return f"{first.year}/{first.month}/{first.day}"
    if first.year == last.year and first.month == last.month:
        return f"{first.year}/{first.month}/{first.day}-{last.day}"
    if first.year == last.year:
        return f"{first.year}/{first.month}/{first.day}-{last.month}/{last.day}"
    return f"{first.year}/{first.month}/{first.day}-{last.year}/{last.month}/{last.day}"


def parse_date_from_text(text: Any, cfg: dict, default_year: int | None) -> date | None:
    """只取一个日期（区间取起始日），给 --inspect 之类的场景用。"""
    found = parse_dates_from_text(text, cfg, default_year)
    return found[0] if found else None


def parse_date_from_cell(value: Any) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    ts = pd.to_datetime(text, errors="coerce")
    if pd.isna(ts):
        return None
    try:
        return ts.date()
    except AttributeError:
        return None


def row_date(record: dict, cfg: dict) -> date | None:
    """一条通话的数据日期：优先日期列，其次任务说明里的日期（区间取最晚那天）。"""
    col_date = parse_date_from_cell(record.get("date_col"))
    if col_date is not None:
        return col_date
    found = parse_dates_from_text(record.get("task_desc"), cfg, None)
    return max(found) if found else None


def apply_date_filter(df: pd.DataFrame, cfg: dict, layout: Layout, stamp: str,
                      stats: dict) -> pd.DataFrame:
    """只保留「每个项目最新一天」的数据，避免把昨天的导出混进今天。

    ingest.date_filter:
        latest  每个项目只保留它自己最新那一天（默认）
        stamp   只保留 通话日期 == 报告日期戳（20261021）的行
        off     不筛选（旧行为，多天会相加）
    没有日期的行一律保留（判断不了，只能放行），并在告警里点名。
    """
    mode = str(cfg["ingest"].get("date_filter", "latest")).lower()
    if mode in ("off", "none", ""):
        return df

    project_of = build_project_resolver(cfg)
    result_of = build_result_mapper(cfg)
    recs = [r._asdict() for r in df.itertuples(index=False)]
    df = df.copy()
    df["_rowdate"] = pd.to_datetime([row_date(r, cfg) for r in recs])
    df["_proj"] = [project_of(r)[0] for r in recs]

    real = df["result"].map(result_of).isin(["pass", "fail", "optimize"])
    if mode == "stamp":
        try:
            target = datetime.strptime(stamp, "%Y%m%d").date()
        except ValueError:
            logging.warning("报告日期戳 %r 解析失败，日期过滤退回 latest", stamp)
            mode = "latest"
        else:
            target_ts = pd.Timestamp(target)
            keep = df["_rowdate"].isna() | (df["_rowdate"] == target_ts)
            dropped = df[~keep]
            if len(dropped):
                per = (dropped.dropna(subset=["_rowdate"])
                       .groupby(["_proj", dropped["_rowdate"].dt.date])
                       .size().sort_values(ascending=False))
                sample = ", ".join(f"{p}({d}:{n})" for (p, d), n in per.head(6).items())
                stats.setdefault("date_filter", []).append(
                    f"date_filter=stamp：只保留 {target:%Y-%m-%d} 的通话，"
                    f"排除 {len(dropped)} 条（{sample}）")
            return df[keep].drop(columns=["_rowdate", "_proj"])

    # latest：每个项目取「有真实结果的行」里的最大日期
    latest = (df.loc[real].dropna(subset=["_rowdate", "_proj"])
                .groupby("_proj")["_rowdate"].max())
    mapped = df["_proj"].map(latest)
    keep = df["_rowdate"].isna() | mapped.isna() | (df["_rowdate"] == mapped)
    dropped = df[~keep]
    if len(dropped):
        per = (dropped.dropna(subset=["_rowdate"])
               .groupby(["_proj", dropped["_rowdate"].dt.date])
               .size().sort_values(ascending=False))
        sample = ", ".join(f"{p} {d}({n})" for (p, d), n in per.head(8).items())
        msg = (f"date_filter=latest：每个项目只统计最新一天，排除了 {len(dropped)} 条"
               f"更早日期的数据 —— {sample}")
        stats.setdefault("date_filter", []).append(msg)
        logging.info("%s", msg)
    no_date = int(df["_rowdate"].isna().sum())
    if no_date:
        stats.setdefault("date_filter", []).append(
            f"{no_date} 条通话在任务说明里读不出日期，已保留、未参与日期过滤")
    out = df[keep].drop(columns=["_rowdate", "_proj"])
    # 项目最新日期，用来把日期格写成单日
    stats["latest_dates"] = {str(k): v.date() for k, v in latest.items()}
    return out


# =============================================================================
# 5. Aggregate：逐项目统计
# =============================================================================
@dataclass
class ProjectAgg:
    project: str
    col: int
    n_rows: int = 0
    n_pass: int = 0
    n_fail: int = 0
    n_optimize: int = 0
    n_blank: int = 0
    n_unknown: int = 0
    date_min: date | None = None
    date_max: date | None = None
    date_source: str = ""
    fail_breakdown: dict[tuple[str, str], int] = field(default_factory=dict)
    opt_breakdown: dict[tuple[str, str], int] = field(default_factory=dict)
    unmapped_cases: int = 0
    multi_collapsed: int = 0
    unmapped_samples: list[str] = field(default_factory=list)
    # 度量累加器：bucket -> {"sum","n","min","max","set"}（对齐 MetricFlow/Cube 的 measure）
    m_acc: dict[str, dict] = field(default_factory=dict)

    def m(self, bucket: str) -> dict:
        return self.m_acc.setdefault(
            bucket, {"sum": 0.0, "n": 0, "min": None, "max": None, "set": set()})

    def count_of(self, bucket: str) -> int:
        return {"pass": self.n_pass, "fail": self.n_fail,
                "optimize": self.n_optimize, "blank": self.n_blank}.get(bucket, 0)

    def value(self, bucket: str, cfg: dict | None = None) -> float | int:
        """某个状态桶要写进模板的数字：count / count_distinct / sum / avg / min / max。"""
        spec = _measure_spec(cfg or {}, bucket)
        agg = spec["agg"]
        if agg == "count":
            return self.count_of(bucket)
        acc = self.m(bucket)
        if agg == "count_distinct":
            out = len(acc["set"])
        elif agg == "sum":
            out = acc["sum"]
        elif agg == "avg":
            out = (acc["sum"] / acc["n"]) if acc["n"] else 0
        elif agg == "min":
            out = acc["min"] if acc["min"] is not None else 0
        elif agg == "max":
            out = acc["max"] if acc["max"] is not None else 0
        else:
            out = self.count_of(bucket)
        return _format_measure(out, spec["format"])

    def volume(self, exclude_blank: bool = False) -> int:
        base = self.n_pass + self.n_fail + self.n_optimize
        return base if exclude_blank else self.n_rows

    def date_text(self) -> str | None:
        return format_date_range(self.date_min, self.date_max)

    def breakdown_total(self, which: str) -> int:
        data = self.fail_breakdown if which == "fail" else self.opt_breakdown
        return sum(data.values())


MEASURE_AGGS = ("count", "count_distinct", "sum", "avg", "min", "max")
MEASURE_FORMATS = ("int", "float", "percent", "currency")


def _measure_spec(cfg: dict, bucket: str) -> dict:
    """取某个状态桶的度量定义（= MetricFlow / Cube 的 measure）。默认 count。"""
    raw = ((cfg.get("quantify") or {}).get("measures") or {}).get(bucket) or {}
    if not isinstance(raw, dict):
        raw = {}
    agg = str(raw.get("agg", "count")).strip().lower() or "count"
    if agg == "countdistinct":
        agg = "count_distinct"
    if agg == "average":
        agg = "avg"
    if agg not in MEASURE_AGGS:
        raise ConfigError(
            f"quantify.measures.{bucket}.agg = {agg!r} 不支持，可选 {', '.join(MEASURE_AGGS)}")
    fmt = str(raw.get("format", "int")).strip().lower() or "int"
    if fmt not in MEASURE_FORMATS:
        raise ConfigError(
            f"quantify.measures.{bucket}.format = {fmt!r} 不支持，可选 {', '.join(MEASURE_FORMATS)}")
    return {"agg": agg, "expr": raw.get("expr"), "format": fmt}


def _format_measure(value: float, fmt: str) -> float | int:
    if fmt == "int":
        return int(round(value))
    return round(float(value), 2)


def _find_group(groups: list[Group], category_text: str,
                alias: dict[str, str]) -> Group | None:
    key = norm(alias.get(norm(category_text), norm(category_text)))
    if not key:
        return None
    for g in groups:
        if norm(g.label) == key:
            return g
    for g in groups:
        gl = norm(g.label)
        if gl and (gl in key or key in gl):
            return g
    return None


def _resolve_child(groups: list[Group], category_text: str, reason_text: str,
                   cat_alias: dict[str, str], reason_alias: dict[str, str],
                   allow_fallback: bool = True) -> tuple[str, str] | None:
    group = _find_group(groups, category_text, cat_alias)
    if group is None:
        return None
    reason_key = norm(reason_alias.get(norm(reason_text), norm(reason_text)))
    for child_label in group.children:
        if norm(child_label) == reason_key:
            return (group.label, child_label)
    if allow_fallback and group.fallback_row is not None:
        label = group.child_label(group.fallback_row)
        if label:
            return (group.label, label)
    return None


def _cats_norm(categories: list[str], cat_alias: dict[str, str]) -> list[str]:
    out = []
    for c in categories:
        k = norm(cat_alias.get(norm(c), norm(c)))
        if k and k not in out:
            out.append(k)
    return out


def _group_hit(group: Group, cats_norm: list[str]) -> bool:
    gl = norm(group.label)
    for c in cats_norm:
        if gl == c or (gl and (gl in c or c in gl)):
            return True
    return False


def _groups_signature(groups: list[Group]) -> tuple:
    return tuple((g.label, tuple(g.children.keys()), g.fallback_row) for g in groups)


def resolve_reason_targets(groups: list[Group], categories: list[str],
                           reasons: list[str], cat_alias: dict[str, str],
                           reason_alias: dict[str, str],
                           cache: dict[tuple, list[tuple[str, str]]] | None = None
                           ) -> list[tuple[str, str]]:
    """把一级原因落到模板行；传入局部 cache 时按完整结构键缓存，绝不跨表串键。"""
    if cache is not None:
        key = (_groups_signature(groups), tuple(categories), tuple(reasons))
        hit = cache.get(key)
        if hit is not None:
            return list(hit)
        out = _resolve_reason_targets_uncached(
            groups, categories, reasons, cat_alias, reason_alias)
        if len(cache) < 20000:
            cache[key] = list(out)
        return out
    return _resolve_reason_targets_uncached(
        groups, categories, reasons, cat_alias, reason_alias)


def _resolve_reason_targets_uncached(groups: list[Group], categories: list[str],
                                     reasons: list[str], cat_alias: dict[str, str],
                                     reason_alias: dict[str, str]) -> list[tuple[str, str]]:
    """把「一级原因」落到模板行。

    关键：**由原因自身决定落在哪个分组**，与标签的书写顺序无关。
      * 原因在模板某个分组里有同名子行 → 落到那一行；
        若该行在多个分组都存在（如「其他问题」）→ 只有分类里提到的那几个分组才计，
        所以「分类=基建,业务 + 原因=其他问题」会各计一次（重复计数是预期行为）。
      * 原因在模板里根本没有 → 按分类归到该分组的「其他问题」。
    """
    cats_norm = _cats_norm(categories, cat_alias)
    rsns = reasons or [""]
    targets: list[tuple[str, str]] = []

    for rsn in rsns:
        rk = norm(reason_alias.get(norm(rsn), norm(rsn)))
        hits: list[tuple[Group, str]] = []
        if rk:
            for g in groups:
                for cl in g.children:
                    if norm(cl) == rk:
                        hits.append((g, cl))
        if hits:
            preferred = [(g, cl) for g, cl in hits if _group_hit(g, cats_norm)]
            for g, cl in (preferred or hits):
                pair = (g.label, cl)
                if pair not in targets:
                    targets.append(pair)
            continue
        # 模板里没有这个原因 → 按分类退到「其他问题」
        for cat in (categories or [""]):
            group = _find_group(groups, cat, cat_alias)
            if group is not None and group.fallback_row is not None:
                label = group.child_label(group.fallback_row)
                if label and (group.label, label) not in targets:
                    targets.append((group.label, label))
    return targets


def expand_pairs(categories: list[str], reasons: list[str],
                 policy: str) -> list[tuple[str, str]]:
    """把一个单元格里的多值（分类、原因）配成对（按位置，仅老策略使用）。"""
    cats = categories or [""]
    rsns = reasons or [""]
    if policy == "primary":
        return [(cats[0], rsns[0])]
    if len(cats) == len(rsns):
        return list(zip(cats, rsns))
    if len(cats) == 1:
        return [(cats[0], r) for r in rsns]
    if len(rsns) == 1:
        return [(c, rsns[0]) for c in cats]
    return [(cats[i] if i < len(cats) else cats[-1],
             rsns[i] if i < len(rsns) else rsns[-1])
            for i in range(max(len(cats), len(rsns)))]


def aggregate(std: pd.DataFrame, cfg: dict, layout: Layout,
              stats: dict | None = None) -> dict[str, ProjectAgg]:
    """聚合。stats 传入时，会额外收集「识别不出项目」的行，供 QA 提示。"""
    ing = cfg["ingest"]
    policy = str(ing.get("multi_value_policy", "first"))
    cat_alias = {norm(k): str(v) for k, v in cfg.get("clean", {}).get("category_alias", {}).items()}
    reason_alias = {norm(k): str(v) for k, v in cfg.get("clean", {}).get("reason_alias", {}).items()}
    result_of = build_result_mapper(cfg)
    project_of = build_project_resolver(cfg)

    aggs: dict[str, ProjectAgg] = {
        p: ProjectAgg(project=p, col=c) for p, c in layout.project_cols.items()
    }

    # 按「取值」缓存：同一份导出里 task_desc/task_type 的种类远少于行数，
    # 逐行重跑 11 条项目正则 + 5 条日期正则是 1000 文件时的主要瓶颈。
    proj_cache: dict[tuple[str, str], str | None] = {}
    date_cache: dict[tuple[str, str, str], object] = {}
    reason_cache: dict[tuple, list[tuple[str, str]]] = {}

    for row in std.itertuples(index=False):
        record = row._asdict()
        bucket = result_of(record.get("result"))
        pkey = (str(record.get("task_desc") or ""), str(record.get("task_type") or ""))
        if pkey in proj_cache:
            project = proj_cache[pkey]
        else:
            project, _ = project_of(record)
            proj_cache[pkey] = project
        if project is None or project not in aggs:
            if stats is not None:
                key = str(record.get("task_desc") or record.get("task_type") or "").strip()
                if project is None:
                    # 规则没覆盖到
                    bucket_unmapped = stats.setdefault("unmapped", {})
                    bucket_unmapped[key] = bucket_unmapped.get(key, 0) + 1
                else:
                    # 认出了项目，但模板表头里没有这一列（多半是模板改名了）
                    missing = stats.setdefault("not_in_template", {})
                    missing[project] = missing.get(project, 0) + 1
            continue
        agg = aggs[project]
        agg.n_rows += 1
        if bucket == "pass":
            agg.n_pass += 1
        elif bucket == "fail":
            agg.n_fail += 1
        elif bucket == "optimize":
            agg.n_optimize += 1
        elif bucket == "blank":
            agg.n_blank += 1
        else:
            agg.n_unknown += 1

        # 度量累加（只有配置成非 count 的桶才需要算）
        if bucket in ("pass", "fail", "optimize"):
            spec = _measure_spec(cfg, bucket)
            if spec["agg"] != "count":
                acc = agg.m(bucket)
                if spec["agg"] == "count_distinct":
                    raw_val = (record.get(f"measure_{bucket}")
                               if spec.get("expr") else record.get("call_id"))
                    token = (str(raw_val).strip()
                             if raw_val is not None and not (isinstance(raw_val, float) and pd.isna(raw_val))
                             else "")
                    if token:
                        acc["set"].add(token)
                else:
                    num = _parse_numeric_scalar(record.get(f"measure_{bucket}"))
                    if num is not None and math.isfinite(num):
                        acc["sum"] += num
                        acc["n"] += 1
                        acc["min"] = num if acc["min"] is None else min(acc["min"], num)
                        acc["max"] = num if acc["max"] is None else max(acc["max"], num)

        # 一条通话只取它自己的一个日期（区间写法取最晚那天），
        # 这样「2026/10/14-15」这种任务说明不会把日期格又拉成区间
        dkey = pkey + (str(record.get("date_col") or ""),)
        if dkey in date_cache:
            when = date_cache[dkey]
        else:
            when = row_date(record, cfg)
            date_cache[dkey] = when
        if when is not None:
            if agg.date_min is None or when < agg.date_min:
                agg.date_min = when
            if agg.date_max is None or when > agg.date_max:
                agg.date_max = when
            agg.date_source = "数据内日期"

        if bucket not in ("fail", "optimize"):
            continue
        groups = layout.fail_groups if bucket == "fail" else layout.opt_groups
        targets = agg.fail_breakdown if bucket == "fail" else agg.opt_breakdown
        categories = split_multi(record.get("category"))
        reasons = split_multi(record.get("reason1"))
        # 由一级原因自身决定落哪个分组，与标签书写顺序无关
        hits = resolve_reason_targets(groups, categories, reasons,
                                      cat_alias, reason_alias, cache=reason_cache)
        if not hits:
            _note_unmapped(agg, categories[0] if categories else "",
                           reasons[0] if reasons else "")
            continue
        if policy == "split":
            for hit in hits:
                targets[hit] = targets.get(hit, 0) + 1
        else:
            # first / primary：一条通话只计一次
            hit = hits[0]
            targets[hit] = targets.get(hit, 0) + 1
            if len(hits) > 1:
                agg.multi_collapsed += 1
    return aggs


def _note_unmapped(agg: ProjectAgg, category: str, reason: str) -> None:
    agg.unmapped_cases += 1
    sample = f"{category or '(空分类)'} / {reason or '(空原因)'}"
    if sample not in agg.unmapped_samples and len(agg.unmapped_samples) < 5:
        agg.unmapped_samples.append(sample)


def fill_date_fallbacks(aggs: dict[str, ProjectAgg], cfg: dict,
                        file_mtime: date | None) -> list[str]:
    """项目里没有任何日期时，按 fallback 顺序兜底，并返回告警文案。"""
    order = [str(x) for x in cfg.get("date", {}).get("fallback", [])]
    known = [a.date_max for a in aggs.values() if a.date_max]
    global_max = max(known) if known else None
    notes: list[str] = []
    for agg in aggs.values():
        if agg.date_max is not None or agg.n_rows == 0:
            continue
        for step in order:
            if step == "project_max":
                continue
            if step == "global_max" and global_max:
                agg.date_min = agg.date_max = global_max
                agg.date_source = "全局最大日期(兜底)"
                break
            if step == "file_mtime" and file_mtime:
                agg.date_min = agg.date_max = file_mtime
                agg.date_source = "文件修改时间(兜底)"
                break
        if agg.date_max is not None:
            notes.append(f"{agg.project}: 明细里没有通话日期，已用「{agg.date_source}」"
                         f"→ {agg.date_text()}")
    return notes


# =============================================================================
# 6. Excel 写入
# =============================================================================
def _is_formula(ws, row: int, col: int) -> bool:
    v = ws.cell(row, col).value
    return isinstance(v, str) and v.startswith("=")


_EXCEL_NUMBER_FORMATS = {
    "int": "0",
    "float": "0.00",
    "percent": "0.00%",
    "currency": "#,##0.00",
}


def write_workbook(aggs: dict[str, ProjectAgg], detail: pd.DataFrame, layout: Layout,
                   cfg: dict, paths: dict[str, Path], stamp: str) -> Path:
    template = paths["template_excel"]
    if not template.exists():
        raise ConfigError(f"模板不存在: {template}")
    _validate_xlsx(template)
    safe_stamp = _safe_stamp(stamp)
    safe_title = _safe_filename_part(cfg["report"].get("title", "汇总日报"), "汇总日报")
    out_dir = paths["output_dir"]
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{safe_title}_{safe_stamp}.xlsx"
    if out_path.exists() and cfg["app"].get("backup_before_write", True):
        try:
            backup_file(out_path, paths["backup_dir"])
        except OSError as e:
            logging.warning("备份旧输出失败（文件可能正被 Excel 打开），继续: %s", e)

    wb = load_workbook(template)
    try:
        ws = wb[layout.sheet]
        exclude_blank = bool(cfg["ingest"].get("volume_exclude_blank", False))
        written = 0

        for project, col in layout.project_cols.items():
            agg = aggs.get(project)
            volume = agg.volume(exclude_blank) if agg else 0
            n_pass = agg.value("pass", cfg) if agg else 0
            n_fail = agg.value("fail", cfg) if agg else 0
            n_opt = agg.value("optimize", cfg) if agg else 0

            # 日期写成文本：2026/10/15 或 2026/10/14-15；当天没有该项目的任务就写 N/A
            cell = ws.cell(layout.date_row, col)
            no_date = str(cfg["excel"].get("no_date_text", "N/A"))
            text = (agg.date_text() if agg else None) or no_date
            cell.value = _sanitize_excel_cell(text)
            cell.number_format = "General"

            if not _is_formula(ws, layout.volume_row, col):
                ws.cell(layout.volume_row, col).value = int(volume)

            for bucket, row, value in (
                ("pass", layout.pass_row, n_pass),
                ("fail", layout.fail_row, n_fail),
                ("optimize", layout.optimize_row, n_opt),
            ):
                if not _is_formula(ws, row, col):
                    spec = _measure_spec(cfg, bucket)
                    target_cell = ws.cell(row, col)
                    if spec["format"] == "int":
                        target_cell.value = int(round(value))
                    else:
                        target_cell.value = float(value)
                        target_cell.number_format = _EXCEL_NUMBER_FORMATS[spec["format"]]

            for groups, data in ((layout.fail_groups, agg.fail_breakdown if agg else {}),
                                 (layout.opt_groups, agg.opt_breakdown if agg else {})):
                for group in groups:
                    subtotal = 0
                    for child_label, child_row in group.children.items():
                        count = int(data.get((group.label, child_label), 0))
                        subtotal += count
                        if not _is_formula(ws, child_row, col):
                            # 没有数字就空着，不写 0
                            ws.cell(child_row, col).value = count if count else None
                    if not _is_formula(ws, group.row, col):
                        ws.cell(group.row, col).value = subtotal if subtotal else None
            written += 1

        if bool(cfg["excel"].get("fill_detail", True)):
            _write_detail_sheet(wb, detail, cfg)

        if bool(cfg["excel"].get("force_full_recalc", True)):
            try:
                wb.calculation.fullCalcOnLoad = True
                wb.calculation.forceFullCalc = True
                wb.calculation.calcMode = "auto"
            except Exception:  # pragma: no cover - 老版本 openpyxl 兜底
                pass

        # 写之前先看一眼有没有 Excel 锁文件，能提前提醒（真正的兜底在下面的 save）
        lock_file = out_dir / f"~${out_path.name}"
        if lock_file.exists():
            logging.warning("检测到「%s」正在 Excel 里打开（存在 %s）。建议先关掉再跑，"
                            "否则本次会写成带时间戳的副本。", out_path.name, lock_file.name)

        try:
            wb.save(out_path)
        except PermissionError:
            # 目标文件正被 Excel 打开（目录里有 ~$ 锁文件）→ 换个文件名写，别把整批搞挂
            alt = out_dir / f"{out_path.stem}_{_now(cfg):%H%M%S}{out_path.suffix}"
            wb.save(alt)
            logging.warning("目标文件正被占用（多半是 Excel 打开着 %s），已改写到 %s",
                            out_path.name, alt.name)
            out_path = alt
    finally:
        wb.close()
    logging.info("Excel 已写入 %d 个项目 → %s", written, out_path)
    return out_path


def _write_detail_sheet(wb, detail: pd.DataFrame, cfg: dict) -> None:
    name = str(cfg["excel"].get("detail_sheet", "导出源数据"))
    if name not in wb.sheetnames:
        logging.warning("模板里没有「%s」sheet，跳过明细写入", name)
        return
    ws = wb[name]
    slots = [("call_id", 1), ("task_desc", 2), ("result", 3), ("category", 4),
             ("reason1", 5), ("reason2", 6), ("note", 7), (None, 8),
             ("review", 9), ("review_note", 10)]
    writable_cols = [col for key, col in slots if key is not None]
    need = max(len(detail) + 1, ws.max_row)
    for r in range(2, need + 1):
        for c in writable_cols:
            cell = ws.cell(r, c)
            if isinstance(cell, MergedCell) or _is_formula(ws, r, c):
                continue
            cell.value = None
    for i, row in enumerate(detail.itertuples(index=False), start=2):
        record = row._asdict()
        for key, col in slots:
            if key is None:
                continue
            value = record.get(key)
            if value is None or (isinstance(value, float) and pd.isna(value)):
                continue
            cell = ws.cell(i, col)
            if isinstance(cell, MergedCell):
                continue
            cell.value = _sanitize_excel_cell(value)
    logging.info("明细 sheet 已写入 %d 行", len(detail))


# =============================================================================
# 7. QA
# =============================================================================
def run_qa(aggs: dict[str, ProjectAgg], layout: Layout, cfg: dict,
           date_notes: list[str]) -> dict[str, list[str]]:
    qa = cfg.get("qa", {})
    errors: list[str] = []
    warnings: list[str] = []
    exclude_blank = bool(cfg["ingest"].get("volume_exclude_blank", False))
    # 配置了 sum/avg/distinct 时，「各状态之和 == 总行数」不再成立，跳过这类计数校验
    all_measures_are_count = all(
        _measure_spec(cfg, k)["agg"] == "count" for k in ("pass", "fail", "optimize"))

    if qa.get("pass_fail_sum_check", True) and all_measures_are_count:
        for agg in aggs.values():
            if agg.n_rows == 0:
                continue
            total = (agg.n_pass + agg.n_fail + agg.n_optimize + agg.n_blank + agg.n_unknown)
            if total != agg.n_rows:
                errors.append(f"{agg.project}: 各状态之和 {total} != 总行数 {agg.n_rows}")
            if agg.n_unknown:
                errors.append(f"{agg.project}: 有 {agg.n_unknown} 行结果值无法识别")

    if qa.get("breakdown_sum_check", True):
        policy = str(cfg["ingest"].get("multi_value_policy", "split"))
        for agg in aggs.values():
            for label, have, data in (("不通过", agg.n_fail, "fail"),
                                      ("待优化", agg.n_optimize, "optimize")):
                if not have:
                    continue
                got = agg.breakdown_total(data)
                if got == have:
                    continue
                delta = got - have
                if delta > 0:
                    warnings.append(
                        f"{agg.project}: {label} {have} 条，原因明细 {got} 条，"
                        f"多出 {delta} 条（多标签重复计数，策略={policy}，属预期）")
                else:
                    warnings.append(
                        f"{agg.project}: {label} {have} 条，原因明细 {got} 条，"
                        f"少 {-delta} 条（原因在模板里没有对应行，已归到该分组的"
                        f"「其他问题」）")
            if agg.unmapped_cases:
                warnings.append(
                    f"{agg.project}: {agg.unmapped_cases} 处原因无法落到模板行，"
                    f"样例 {agg.unmapped_samples}")
            if agg.multi_collapsed:
                warnings.append(
                    f"{agg.project}: {agg.multi_collapsed} 条通话填了多个分类/原因，"
                    f"已按第一条能落位的原因只计一次（multi_value_policy="
                    f"{cfg['ingest'].get('multi_value_policy', 'first')}）")

    max_lag = qa.get("max_data_time_lag_days")
    if max_lag is not None:
        todays = [a.date_max for a in aggs.values() if a.date_max]
        if todays:
            newest = max(todays)
            lag = (date.today() - newest).days
            if lag > int(max_lag):
                warnings.append(
                    f"数据时间滞后 {human_delta(lag)}（最新 {newest:%Y-%m-%d}，今天 "
                    f"{date.today():%Y-%m-%d}），阈值 {max_lag} 天")

    blank_total = sum(a.n_blank for a in aggs.values())
    rl = roles(cfg)
    if blank_total:
        if exclude_blank:
            warnings.append(
                f"{rl['volume']}已排除 {blank_total} {rl['unit']}{rl['blank']}"
                f"（错误率分母同样不含它们）")
        else:
            warnings.append(
                f"{rl['volume']}按「unique {rl['id']}」计，含 {blank_total} "
                f"{rl['unit']}{rl['blank']}（错误率分母已包含这些）")

    required = qa.get("required_projects") or list(layout.project_cols.keys())
    present = {a.project for a in aggs.values() if a.n_rows > 0}
    missing = [p for p in required if p not in present]
    if missing:
        warnings.append(f"没有数据的项目（{len(missing)} 个）: {', '.join(missing)}")

    warn_ratio = qa.get("blank_ratio_warn")
    raw_per_proj = qa.get("blank_ratio_warn_by_project") or {}
    per_proj = ({str(k): float(v) for k, v in raw_per_proj.items()}
                if isinstance(raw_per_proj, dict) else {})
    if warn_ratio is not None or per_proj:
        for agg in aggs.values():
            limit = per_proj.get(agg.project, warn_ratio)
            if limit is None or not agg.n_rows:
                continue
            if agg.n_blank / agg.n_rows > float(limit):
                warnings.append(
                    f"{agg.project}: {rl['blank']} {agg.n_blank} {rl['unit']}，占 "
                    f"{agg.n_blank / agg.n_rows:.0%}，超过阈值 {float(limit):.0%}"
                    f"（若这些确实是「{rl['blank']}」则正常；若是空行说明导出不全）")
    warnings.extend(date_notes)
    return {"errors": errors, "warnings": warnings}


# =============================================================================
# 8. Markdown 日报
# =============================================================================
def _aggregate_overall_measure(live: list[ProjectAgg], bucket: str, cfg: dict) -> float | int:
    """跨项目重新聚合度量（avg/min/max/count_distinct 从 m_acc 重新算，绝不直接 sum）。"""
    spec = _measure_spec(cfg, bucket)
    agg = spec["agg"]
    if agg == "count":
        return sum(a.count_of(bucket) for a in live)
    accs = [a.m_acc[bucket] for a in live if bucket in a.m_acc]
    if agg == "count_distinct":
        merged: set = set()
        for acc in accs:
            merged.update(acc["set"])
        out: float = float(len(merged))
    elif agg == "sum":
        out = sum(acc["sum"] for acc in accs)
    elif agg == "avg":
        tot_n = sum(acc["n"] for acc in accs)
        out = (sum(acc["sum"] for acc in accs) / tot_n) if tot_n else 0.0
    elif agg == "min":
        vals = [acc["min"] for acc in accs if acc["min"] is not None]
        out = min(vals) if vals else 0.0
    elif agg == "max":
        vals = [acc["max"] for acc in accs if acc["max"] is not None]
        out = max(vals) if vals else 0.0
    else:
        return sum(a.count_of(bucket) for a in live)
    return _format_measure(out, spec["format"])


def write_report(aggs: dict[str, ProjectAgg], layout: Layout, qa_result: dict,
                 cfg: dict, paths: dict[str, Path], stamp: str,
                 sources: list[dict], stats: dict | None = None) -> Path:
    safe_stamp = _safe_stamp(stamp)
    report_dir = paths["report_dir"] / safe_stamp
    report_dir.mkdir(parents=True, exist_ok=True)
    now = _now(cfg)
    stats = stats or {}
    ing = cfg["ingest"]
    exclude_blank = bool(ing.get("volume_exclude_blank", False))
    title = str(cfg["report"].get("title", "汇总日报"))

    live = [aggs[p] for p in layout.project_cols if aggs.get(p) and aggs[p].n_rows]
    total = sum(a.volume(exclude_blank) for a in live)
    # 三个状态可能配的是 sum/avg/distinct 等度量，报表从 m_acc 重新聚合，避免对 avg/min/max 求和
    count_mode = all(_measure_spec(cfg, k)["agg"] == "count"
                     for k in ("pass", "fail", "optimize"))
    passed = _aggregate_overall_measure(live, "pass", cfg)
    failed = _aggregate_overall_measure(live, "fail", cfg)
    optimized = _aggregate_overall_measure(live, "optimize", cfg)
    if count_mode:
        rate = f"{passed / total * 100:.2f}%" if total else "0.00%"
        err_rate = f"{failed / total * 100:.2f}%" if total else "0.00%"
    else:
        rate = err_rate = "—"   # 度量不是计数时，占比没有意义


    # ---- 数据指纹：这版到底用了什么输入、什么模板 ----
    tpl = paths["template_excel"]
    try:
        tpl_mtime = datetime.fromtimestamp(tpl.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        tpl_mtime = "?"
    raw_rows = sum(int(s.get("rows", 0)) for s in sources)
    calls = stats.get("calls_after_filter")
    if calls is None:
        calls = sum(int(a.n_rows) for a in live)

    lines = [f"# {title} {now:%Y-%m-%d}", ""]
    rl = roles(cfg)
    unit = rl["unit"]
    vol_label = f"已扣{rl['blank']}" if exclude_blank else f"含{rl['blank']}"
    lines += ["## 1. 总览", "",
              f"- 生成时间：{now:%Y-%m-%d %H:%M:%S}",
              f"- 数据来源文件：{len(sources)} 个",
              f"- 有数据的项目：{len(live)} / {len(layout.project_cols)}",
              f"- {rl['volume']}（unique {rl['id']}，{vol_label}）：{total}",
              f"- {rl['pass']}：{passed}（{rate}）",
              f"- {rl['fail']}：{failed}（{err_rate}）",
              f"- {rl['optimize']}：{optimized}",
              f"- 其中{rl['blank']}：{sum(a.n_blank for a in live)}"
              + (f"（已计入{rl['volume']}）" if not exclude_blank else "（未计入）"), ""]

    # ---- 口径与指纹（口径变了数字就会变，所以必须留痕）----
    measure_note = "；".join(
        f"{rl[k]}={_measure_spec(cfg, k)['agg']}"
        + (f"({_measure_spec(cfg, k)['expr']})" if _measure_spec(cfg, k)["expr"] else "")
        for k in ("pass", "fail", "optimize"))
    filter_label = {"latest": "每项目只取最新一天",
                    "stamp": f"只取 {stamp} 当天",
                    "off": "不筛选（多天相加）"}.get(
        str(ing.get("date_filter", "latest")).lower(), str(ing.get("date_filter")))
    lines += ["## 2. 运行口径", "",
              f"- {rl['volume']}：{vol_label}（{rl['pass']} + {rl['fail']} + "
              f"{rl['optimize']}）",
              f"- 去重范围：{ing.get('dedupe_scope', 'file')}"
              f"（file = 每个文件内折叠，同一 {rl['id']} 不跨文件合并）",
              f"- 度量：{measure_note}",
              f"- 多标签：{ing.get('multi_value_policy', 'split')}"
              f"（split = 每个标签各计一次，细分原因会重复计数）",
              f"- 日期过滤：{filter_label}",
              f"- 数据指纹：{len(sources)} 个文件 / 原始 {raw_rows} 行（源文件行级）"
              f" / 统计 {calls} {unit} / 明细 {stats.get('detail_rows', 0)} 行",
              f"- 模板：`{tpl.name}`（最后修改 {tpl_mtime}）", ""]

    lines += ["## 3. 分项目", "",
              f"| 项目 | {rl['volume']} | {rl['pass']} | {rl['fail']} | "
              f"{rl['optimize']} | {rl['blank']} | 错误率 | {rl['date']} | 来源 |",
              "|---|---:|---:|---:|---:|---:|---:|---|---|"]
    for agg in live:
        volume = agg.volume(exclude_blank)
        er = (f"{agg.n_fail / volume * 100:.2f}%"
              if volume and _measure_spec(cfg, "fail")["agg"] == "count" else "-")
        lines.append(
            f"| {agg.project} | {volume} | {agg.value('pass', cfg)} | "
            f"{agg.value('fail', cfg)} | "
            f"{agg.value('optimize', cfg)} | {agg.n_blank} | {er} | {agg.date_text() or ''} "
            f"| {agg.date_source} |")
    for project in layout.project_cols:
        agg = aggs.get(project)
        if agg is None or not agg.n_rows:
            lines.append(f"| {project} | 0 | 0 | 0 | 0 | 0 | - | "
                         f"{cfg['excel'].get('no_date_text', 'N/A')} | 无数据 |")
    lines.append("")

    lines += ["## 4. 不通过原因 Top", ""]
    fail_totals: dict[tuple[str, str], int] = {}
    opt_totals: dict[tuple[str, str], int] = {}
    for agg in live:
        for key, value in agg.fail_breakdown.items():
            fail_totals[key] = fail_totals.get(key, 0) + value
        for key, value in agg.opt_breakdown.items():
            opt_totals[key] = opt_totals.get(key, 0) + value
    top_n = int(cfg["report"].get("top_n_reasons", 8))

    def table(totals: dict[tuple[str, str], int], fallback_text: str) -> None:
        if not totals:
            lines.extend([fallback_text, ""])
            return
        lines.extend(["| 分类 | 原因 | 数量 |", "|---|---|---:|"])
        for (group, reason), count in sorted(totals.items(), key=lambda kv: -kv[1])[:top_n]:
            lines.append(f"| {group} | {reason} | {count} |")
        lines.append("")
        total_tags = sum(totals.values())
        lines.extend([f"> 明细合计 {total_tags} 条（多条通话带多个标签时会重复计数，"
                      f"所以可能大于上面的总量）。", ""])

    table(fail_totals, "无归因数据")
    lines += [f"## 5. {rl['optimize']}原因 Top", ""]
    table(opt_totals, "无归因数据")

    lines += ["## 6. QA 校验", ""]
    if qa_result["errors"]:
        lines.append("**错误**")
        lines += [f"- {e}" for e in qa_result["errors"]]
    if qa_result["warnings"]:
        lines.append("**提示**")
        lines += [f"- {w}" for w in qa_result["warnings"]]
    if not qa_result["errors"] and not qa_result["warnings"]:
        lines.append("- 全部通过，无异常")
    lines.append("")

    if cfg["report"].get("include_source_files", True):
        lines += ["## 7. 数据来源", "",
                  "| 文件 | 原始行数(消息级) | 折叠后通话数 | 结果分布(通话级) |",
                  "|---|---:|---:|---|"]
        for item in sources:
            lines.append(f"| {item['file']} | {item['rows']} | {item['calls']} "
                         f"| {item['dist']} |")
        lines.append("")

    lines += ["## 8. 需人工确认", "",
              "- 已填「统计」输入区与「导出源数据」明细，公式由 Excel 打开时重算。",
              "- 若某项日报数量与平台对不上，先看上面 QA 提示里的差异说明。",
              ""]

    safe_title = _safe_filename_part(title.replace(" ", ""), "汇总日报")
    path = report_dir / f"{safe_title}_{safe_stamp}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    logging.info("日报已生成: %s", path)
    return path


# =============================================================================
# 9. 文件流转
# =============================================================================
def move_source(path: Path, target_root: Path) -> Path:
    day_dir = target_root / f"{datetime.now():%Y%m%d}"
    day_dir.mkdir(parents=True, exist_ok=True)
    dst = day_dir / path.name
    if dst.exists():
        dst = day_dir / f"{path.stem}_{datetime.now():%H%M%S}{path.suffix}"
    shutil.move(str(path), str(dst))
    return dst


def wait_file_stable(path: Path, timeout: int = 60, interval: float = 2.0) -> bool:
    last = -1
    stable = 0
    start = time.time()
    while time.time() - start < timeout:
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if size == last:
            stable += 1
            if stable >= 2:
                return True
        else:
            stable = 0
            last = size
        time.sleep(interval)
    return False


# =============================================================================
# 10. 主流程
# =============================================================================
def _prepare_detail(std: pd.DataFrame, cfg: dict, layout: Layout) -> pd.DataFrame:
    """筛出「不通过 + 待优化」的明细行，按项目列顺序排好。"""
    result_of = build_result_mapper(cfg)
    project_of = build_project_resolver(cfg)
    buckets = std["result"].map(result_of)
    keep = buckets.isin(["fail", "optimize"])
    subset = std[keep]
    rows = []
    order = {p: i for i, p in enumerate(layout.project_cols)}
    for row in subset.itertuples(index=False):
        record = row._asdict()
        project, _ = project_of(record)
        # 识别不出项目的行不进明细，保持「导出源数据」与「统计」口径一致；
        # 这类行由 QA 单独告警，提示去补 project.rules
        if project is None or project not in layout.project_cols:
            continue
        bucket = result_of(record.get("result"))
        rows.append({
            "project": project,
            "_order": order.get(project, 999),
            "_bucket": 0 if bucket == "fail" else 1,
            "call_id": record.get("call_id", ""),
            "task_desc": record.get("task_desc", ""),
            "result": record.get("result", ""),
            "category": record.get("category", ""),
            "reason1": record.get("reason1", ""),
            "reason2": record.get("reason2", ""),
            "note": record.get("note", ""),
            "review": record.get("review", ""),
            "review_note": record.get("review_note", ""),
        })
    if not rows:
        return pd.DataFrame(columns=["call_id", "task_desc", "result", "category",
                                     "reason1", "reason2", "note", "review",
                                     "review_note"])
    df = pd.DataFrame(rows)
    df["_cid"] = pd.to_numeric(df["call_id"], errors="coerce")
    df = df.sort_values(["_order", "_bucket", "_cid"],
                        ascending=[True, True, False], na_position="last")
    return df.drop(columns=["project", "_order", "_bucket", "_cid"])


def process_files(files: list[Path], cfg: dict, paths: dict[str, Path],
                  layout: Layout, stamp: str, dry_run: bool = False,
                  do_move: bool = True) -> dict:
    """薄委托：真正的分层编排在 pipeline.run_batch（bronze→silver→gold→checks→输出）。"""
    from .pipeline import run_batch

    return run_batch(files, cfg, paths, layout, stamp,
                     dry_run=dry_run, do_move=do_move)


def _run_replay(date_arg: str, cfg: dict, paths: dict[str, Path], layout: Layout,
                stamp: str, dry_run: bool) -> int:
    """重跑已归档的原始数据（模板改了要重出报告时用）。"""
    day = date_arg or stamp
    proc_root = paths["processed_dir"].resolve()
    src_dir = (proc_root / day).resolve()
    inside_proc = src_dir == proc_root or proc_root in src_dir.parents
    if not inside_proc or not src_dir.exists():
        candidate = Path(day)
        if candidate.exists() and candidate.is_dir():
            src_dir = candidate.resolve()
            day = _safe_filename_part(src_dir.name, stamp)
        else:
            logging.error("找不到已处理目录: %s", paths["processed_dir"] / day)
            logging.error("现在有的日期目录: %s",
                          [p.name for p in sorted(paths["processed_dir"].glob("*"))
                           if p.is_dir()][-5:])
            return 2
    else:
        day = _safe_stamp(day)

    files = collect_files(src_dir, cfg)
    if not files:
        files = [p for p in sorted(src_dir.glob("*")) if p.is_file()]
    if not files:
        logging.error("目录里没有可处理的文件: %s", src_dir)
        return 2

    logging.info("=== 重跑模式：%d 个文件，来自 %s ===", len(files), src_dir)
    logging.info("    报告日期戳 = %s，处理完不会移动源文件", day)
    process_files(files, cfg, paths, layout, day, dry_run=dry_run, do_move=False)
    return 0


def collect_files(download_dir: Path, cfg: dict) -> list[Path]:
    files: list[Path] = []
    for pattern in cfg["ingest"].get("file_patterns", ["*.xlsx"]):
        files.extend(download_dir.glob(str(pattern)))
    seen: set[Path] = set()
    out: list[Path] = []
    for f in sorted(files):
        if not f.is_file() or f.name.startswith("~$"):
            continue
        if f.suffix.lower() == ".csv" and f.name.endswith(".tmp"):
            continue
        if f in seen:
            continue
        seen.add(f)
        out.append(f)
    return out


def skipped_table_files(download_dir: Path, matched: list[Path]) -> list[Path]:
    """下载目录里没被 file_patterns 命中的表格文件（提醒用，不会处理）。"""
    hit = set(matched)
    out: list[Path] = []
    for pattern in ("*.xlsx", "*.xls", "*.csv"):
        for f in download_dir.glob(pattern):
            if f in hit or f.name.startswith("~$") or not f.is_file():
                continue
            if f not in out:
                out.append(f)
    return out


def scan_once(cfg: dict, paths: dict[str, Path], layout: Layout, stamp: str,
              dry_run: bool = False, do_move: bool = True) -> dict | None:
    download = paths["download_dir"]
    download.mkdir(parents=True, exist_ok=True)
    files = collect_files(download, cfg)
    extra = skipped_table_files(download, files)
    if extra:
        logging.info("下载目录里还有 %d 个表格文件不匹配 ingest.file_patterns，已跳过（不动它们）: %s",
                     len(extra), ", ".join(p.name for p in extra[:6]))
    if not files:
        logging.info("下载目录没有新文件: %s", download)
        logging.info("  若想用已归档的原始数据重跑（比如模板改过），执行：  "
                     "python main.py --replay        （或双击 run.bat replay）")
        return None
    logging.info("发现 %d 个新文件，先确认下载是否完整（每个约 4 秒，别关窗口）…", len(files))
    stable: list[Path] = []
    unstable: list[Path] = []
    for idx, f in enumerate(files, 1):
        ok = wait_file_stable(f)
        logging.info("      校验 (%d/%d) %s%s", idx, len(files), f.name,
                     "" if ok else "  ← 还在写入，跳过")
        (stable if ok else unstable).append(f)
    if not stable:
        return None
    try:
        return process_files(stable, cfg, paths, layout, stamp,
                             dry_run=dry_run, do_move=do_move)
    except Exception as exc:
        logging.exception("批量处理失败: %s", exc)
        if not dry_run and do_move:
            _dump_failed(stable, paths, exc, cfg)
        raise


def _dump_failed(files: list[Path], paths: dict[str, Path], exc: Exception,
                 cfg: dict | None = None) -> None:
    raw_alert = Path(str((cfg or {}).get("qa", {}).get("alert_file", "alert.log")))
    alert_file = raw_alert if raw_alert.is_absolute() else paths["log_dir"] / raw_alert.name
    try:
        alert_file.parent.mkdir(parents=True, exist_ok=True)
        with alert_file.open("a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now()} [ERROR] 整批处理失败，{len(files)} 个文件已移入失败目录: "
                     f"{type(exc).__name__}: {exc}\n")
    except OSError:
        pass
    for f in files:
        try:
            if f.exists():
                dst = move_source(f, paths["failed_dir"])
                logging.error("已移入失败目录: %s → %s", f.name, dst)
        except Exception:  # pragma: no cover
            logging.exception("移动到失败目录时出错: %s", f)


def inspect_file(path: Path, cfg: dict, layout: Layout) -> None:
    """体检一个原始文件：列映射、结果分布、项目归属、日期、原因落位。"""
    raw, used = read_source_file(path, cfg)
    std, mapping = standardize(raw, cfg)
    result_of = build_result_mapper(cfg)
    project_of = build_project_resolver(cfg)

    print("=" * BOX_WIDTH)
    print(f"文件: {path.name}")
    print(f"用到的 sheet: {used}")
    print(f"原始行数: {len(raw)}")
    print(f"列映射: {mapping}")
    missing = [k for k in ("result", "task_desc", "category", "reason1") if k not in mapping.values()]
    if missing:
        print(f"!! 缺少关键列: {missing}")
    print("-" * BOX_WIDTH)
    blank_mask = (std["call_id"].map(lambda v: not str(v).strip())
                  & std["task_desc"].map(lambda v: not str(v).strip())
                  & std["result"].map(lambda v: not str(v).strip()))
    print(f"全空填充行: {int(blank_mask.sum())}")
    std = std[~blank_mask].reset_index(drop=True)
    dist = std["result"].map(result_of)
    print("结果分布:", {RESULT_LABELS.get(k, k): int(v) for k, v in dist.value_counts().items()})
    print("-" * BOX_WIDTH)

    rows = []
    unmapped: dict[str, int] = {}
    dates: dict[str, set] = {}
    for row in std.itertuples(index=False):
        record = row._asdict()
        project, field = project_of(record)
        if project is None:
            key = str(record.get("task_desc") or record.get("task_type") or "").strip()
            unmapped[key] = unmapped.get(key, 0) + 1
            continue
        when = parse_date_from_cell(record.get("date_col")) or \
            parse_date_from_text(record.get("task_desc"), cfg, None)
        rows.append((project, field, result_of(record.get("result")), when))
        if when is not None:
            dates.setdefault(project, set()).add(when)

    frame = pd.DataFrame(rows, columns=["project", "field", "bucket", "date"])
    if frame.empty:
        print("!! 没有任何行能识别出项目")
    else:
        print("按项目统计：")
        print(f"{'项目':<26}{'通过':>6}{'不通过':>7}{'待优化':>7}{'空白':>6}  {'日期':<12}{'来源'}")
        for project in layout.project_cols:
            sub = frame[frame["project"] == project]
            if sub.empty:
                print(f"{project:<26}{'-':>6}{'-':>7}{'-':>7}{'-':>6}  {'(无数据)'}")
                continue
            ds = sorted(dates.get(project, set()))
            when = format_date_range(ds[0], ds[-1]) if ds else "(无)"
            src = sub["field"].mode().iat[0] if not sub["field"].mode().empty else ""
            print(f"{project:<26}{int((sub['bucket'] == 'pass').sum()):>6}"
                  f"{int((sub['bucket'] == 'fail').sum()):>7}"
                  f"{int((sub['bucket'] == 'optimize').sum()):>7}"
                  f"{int((sub['bucket'] == 'blank').sum()):>6}  {when:<12}{src}")
        stray = set(frame["project"]) - set(layout.project_cols)
        if stray:
            print(f"!! 有数据但模板里没这个项目列: {sorted(stray)}")

    if unmapped:
        print("-" * BOX_WIDTH)
        print(f"!! {sum(unmapped.values())} 行识别不出项目，请往 project.rules 加规则：")
        for text, count in sorted(unmapped.items(), key=lambda kv: -kv[1])[:10]:
            print(f"   {count:>5} 行  «{text[:60]}»")
    if frame.shape[0]:
        print("-" * BOX_WIDTH)
        print("原因落位（不通过）:")
        aggs = aggregate(std, cfg, layout)
        for project in layout.project_cols:
            agg = aggs.get(project)
            if not agg or not agg.n_fail:
                continue
            parts = [f"{g}/{c}={n}" for (g, c), n in sorted(agg.fail_breakdown.items())]
            print(f"  {project}: 不通过 {agg.n_fail} → {', '.join(parts) or '(无)'}")
            if agg.unmapped_cases:
                print(f"     !! {agg.unmapped_cases} 处落不到模板行: {agg.unmapped_samples}")
    print("=" * BOX_WIDTH)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="excelreport",
        description="按 Excel 模板自动汇总原始数据并生成日报",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="首次适配新模板：excelreport --init 模板.xlsx  →  生成 config.yaml 草稿")
    parser.add_argument("--once", action="store_true", help="扫描下载目录一次")
    parser.add_argument("--watch", action="store_true", help="常驻轮询")
    parser.add_argument("--interval", type=int, default=300, help="轮询间隔秒数")
    parser.add_argument("--file", nargs="+", help="处理指定文件（可多个）")
    parser.add_argument("--replay", nargs="?", const="", metavar="YYYYMMDD",
                        help="重跑「已处理」里的数据（省略日期=今天）；"
                             "模板改了要重出报告时用，不会移动源文件")
    parser.add_argument("--inspect", help="只体检指定文件，不写任何东西")
    parser.add_argument("--init", metavar="模板.xlsx",
                        help="读取一个 Excel 模板，生成 config.yaml 草稿（= 不带样本的 --scan）")
    parser.add_argument("--scan", metavar="模板.xlsx",
                        help="自助扫描：读模板 + 样本数据，自动生成配置（推荐）")
    parser.add_argument("--samples", metavar="目录",
                        help="--scan 用的样本数据目录（放几个真实导出文件）")
    parser.add_argument("--wizard", nargs="?", const="", metavar="模板.xlsx",
                        help="人工自助：自动推断打底，只把不确定的点逐个问你")
    parser.add_argument("--answers", metavar="答案.json",
                        help="配合 --wizard 的非交互答案（便于自动化/复现）")
    parser.add_argument("--remap", nargs="?", const="", metavar="源文件目录",
                        help="扫描源文件的「任务家族」vs 模板表头，找出改名后对不上的列"
                             "（默认扫 paths.download_dir）")
    parser.add_argument("--case-summary", nargs="?", const="", metavar="目录/文件",
                        help="扫描今天的任务记录，输出「每日case总结」纯文本（不写 Excel）")
    parser.add_argument("--summary-out", metavar="目录",
                        help="--case-summary 的输出目录（默认读 config.case_summary）")
    parser.add_argument("--check", action="store_true",
                        help="只校验配置和模板结构，不处理数据")
    parser.add_argument("--dry-run", action="store_true", help="只计算，不写 Excel/报告/移动")
    parser.add_argument("--no-move", action="store_true", help="不移动源文件")
    parser.add_argument("--date", help="报告日期戳 YYYYMMDD，默认今天")
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    args = parser.parse_args(argv)

    if args.init:
        from .wizard import init_config

        return init_config(Path(args.init), Path(args.config))

    if args.scan is not None or args.wizard is not None:
        from . import wizard as wz

        tpl_arg = (args.scan or args.wizard or "").strip().strip('"')
        if not tpl_arg:
            try:
                tpl_arg = input("模板文件路径: ").strip().strip('"')
            except EOFError:
                tpl_arg = ""
        if not tpl_arg:
            print("!! 需要模板路径，例如： python main.py --scan 模板.xlsx --samples 导出目录")
            return 2
        answers = wz.load_answers(Path(args.answers)) if args.answers else None
        interactive = (args.wizard is not None) and not answers
        return wz.scan(Path(tpl_arg),
                       Path(args.samples) if args.samples else None,
                       Path(args.config),
                       interactive=interactive,
                       answers=answers)

    project_root = Path(__file__).resolve().parent.parent
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = (project_root / config_path) if not config_path.exists() else config_path.resolve()
    cfg = load_config(config_path)
    cfg["_config_path"] = str(config_path)
    base = config_path.resolve().parent
    paths = resolve_paths(cfg, base)

    stamp = _safe_stamp(args.date) if args.date else f"{_now(cfg):%Y%m%d}"

    # case 总结不依赖 Excel 模板，也不写日志目录，先跑，避免桌面目录无权限时被日志拦住
    if args.case_summary is not None:
        from .case_summary import run_case_summary

        source = Path(args.case_summary) if args.case_summary else paths["download_dir"]
        files = [Path(f).resolve() for f in args.file] if args.file else None
        out_dir = Path(args.summary_out) if args.summary_out else None
        return run_case_summary(source, cfg, stamp, out_dir=out_dir, files=files)

    setup_logging(paths["log_dir"])
    logging.info("=== %s v%s 启动 ===", "excel-template-report", VERSION)
    logging.info("配置: %s", config_path)
    logging.info("下载目录: %s", paths["download_dir"])
    logging.info("模板: %s", paths["template_excel"])

    if not paths["template_excel"].exists():
        logging.error("模板不存在: %s", paths["template_excel"])
        return 2
    _validate_xlsx(paths["template_excel"])
    wb = load_workbook(paths["template_excel"], data_only=False)
    try:
        layout = resolve_layout(wb, cfg)
    finally:
        wb.close()
    logging.info("模板结构:\n    %s", layout.describe())

    if args.check:
        print("配置与模板结构校验通过 ✅")
        print(layout.describe())
        print(f"下载目录: {paths['download_dir']}"
              f"（{'存在' if paths['download_dir'].exists() else '不存在'}）")
        print(f"输出目录: {paths['output_dir']}")
        return 0

    if args.remap is not None:
        from .wizard import remap_report

        src = Path(args.remap) if args.remap else paths["download_dir"]
        print(f"扫描目录: {src}")
        return remap_report(cfg, layout, src)

    if args.inspect:
        inspect_file(Path(args.inspect), cfg, layout)
        return 0

    if args.file:
        files = [Path(f).resolve() for f in args.file]
        missing = [str(f) for f in files if not f.exists()]
        if missing:
            logging.error("文件不存在: %s", missing)
            return 2
        process_files(files, cfg, paths, layout, stamp,
                      dry_run=args.dry_run, do_move=not args.no_move)
        return 0

    if args.replay is not None:
        return _run_replay(args.replay, cfg, paths, layout, stamp, args.dry_run)

    if args.watch:
        logging.info("常驻轮询，间隔 %d 秒（Ctrl+C 退出）", args.interval)
        try:
            while True:
                try:
                    scan_once(cfg, paths, layout,
                              _safe_stamp(args.date) if args.date else f"{_now(cfg):%Y%m%d}",
                              dry_run=args.dry_run, do_move=not args.no_move)
                except Exception:
                    logging.exception("本轮处理异常，继续下一轮")
                time.sleep(args.interval)
        except KeyboardInterrupt:
            logging.info("收到 Ctrl+C，退出")
        return 0

    scan_once(cfg, paths, layout, stamp, dry_run=args.dry_run, do_move=not args.no_move)
    return 0


if __name__ == "__main__":
    sys.exit(main())
