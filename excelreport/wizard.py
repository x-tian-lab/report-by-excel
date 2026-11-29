# -*- coding: utf-8 -*-
"""适配向导：把任意「原始导出 + Excel 模板」对齐成一份可量化汇总的配置。

两种启用模式，产物完全相同（一份 config.yaml）：

  自助扫描（自动）
      python main.py --scan 模板.xlsx --samples 导出目录
      —— 读模板认结构，读一批样本数据认列名/状态值/项目/日期，
         能自动生成全部配置，并打印一份「推断报告」列出置信度与待确认项。

  人工自助（交互）
      python main.py --wizard
      —— 自动推断能给的都先给好，只把不确定的点逐个问出来
         （未识别的状态值归到哪一档、没匹配上的任务家族属于哪个项目）。
         也可以用 --answers 传一份 JSON 回答，便于自动化测试。
"""

from __future__ import annotations

import json
import re
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import column_index_from_string, get_column_letter

from .engine import (
    DEFAULT_FALLBACK_CHILDREN,
    DEFAULT_GROUP_LABELS,
    DEFAULT_LABELS,
    DEFAULT_ROLES,
    ConfigError,
    _label_hit,
    _spec_parts,
    dump_yaml_subset,
    norm,
    parse_dates_from_text,
    read_source_file,
    resolve_layout,
    split_multi,
    standardize,
)


def _formula_rows(ws, upto_col: int | None = None) -> set[int]:
    """扫描公式行 = 计算行，不可能是输入行，识别锚点时跳过。"""
    end_col = min(ws.max_column, upto_col if upto_col is not None else 30)
    out: set[int] = set()
    for r in range(2, ws.max_row + 1):
        for c in range(2, end_col + 1):
            v = ws.cell(r, c).value
            if isinstance(v, str) and v.startswith("="):
                out.add(r)
                break
    return out

CANDIDATE_LABELS = {
    "date": [["时间", "日期"], ["日期"], ["date"], ["时间"]],
    "volume": [["总量"], ["合计"], ["总数"], ["数量"], ["total"]],
    "pass": ["通过", "合格", "完成", "pass"],
    "fail": ["不通过", "不合格", "失败", "未通过", "fail"],
    "optimize": ["待定", "待处理", "需改进", "优化", "pending"],
}
CANDIDATE_GROUPS = ["分类一", "分类二", "分类三", "问题分类", "一级分类",
                    "技术问题", "服务问题", "其他问题"]
# 表头里这些是「说明列 / 合计列」，不算项目
NOT_PROJECT = {
    "客户项目", "项目", "项目名称", "项目名", "指标", "统计项", "分类",
    "总计", "合计", "汇总", "小计", "总数", "total", "sum",
}
STATE_KEYS = ("pass", "fail", "optimize", "blank")
STATE_LABELS_CN = {"pass": "通过", "fail": "不通过", "optimize": "待定", "blank": "未处理"}


# =============================================================================
# 一、读模板：认出结构
# =============================================================================
def _rows_text(ws, label_col: int = 2, child_col: int = 3) -> list[tuple[int, str, str]]:
    out = []
    for r in range(2, ws.max_row + 1):
        b = ws.cell(r, label_col).value
        c = ws.cell(r, child_col).value
        bs = str(b).strip() if b is not None else ""
        cs = str(c).strip() if c is not None else ""
        if bs or cs:
            out.append((r, bs, cs))
    return out


def _pick_label_columns(ws) -> tuple[int, int]:
    """猜「行标签列 / 子行标签列」：在 (A,B)(B,C)(C,D) 里选候选命中最多的那组。"""
    best = (2, 3, -1)
    for label_col, child_col in ((1, 2), (2, 3), (3, 4)):
        if label_col > ws.max_column:
            continue
        rows = _rows_text(ws, label_col, child_col)
        det = _detect(ws, rows)
        score = len(det["rows"]) * 10 + sum(1 for _, _, cs in rows if cs)
        if score > best[2]:
            best = (label_col, child_col, score)
    return best[0], best[1]


def _detect(ws, rows: list[tuple[int, str, str]]) -> dict:
    """猜锚点行与分组：先精确相等，再子串；公式行不参与。"""
    skip = _formula_rows(ws)
    cand = [(r, bs) for r, bs, _ in rows if r not in skip]
    found: dict[str, int] = {}
    for key, specs in CANDIDATE_LABELS.items():
        parts = [_spec_parts(s) for s in specs]
        for r, bs in cand:
            nb = norm(bs)
            if any(len(p) == 1 and norm(p[0]) == nb for p in parts):
                found[key] = r
                break
        if key in found:
            continue
        for r, bs in cand:
            if _label_hit(norm(bs), specs):
                found[key] = r
                break

    groups: list[str] = []
    for _, bs, _ in rows:
        nb = norm(bs)
        if any(norm(g) == nb for g in CANDIDATE_GROUPS) and bs not in groups:
            groups.append(bs)
    return {"rows": found, "groups": groups, "formula_rows": sorted(skip)}


def detect_template(template: Path) -> dict:
    """返回 {sheet, header_row, first_col, last_col, projects, labels, groups, 标签列}。"""
    wb = load_workbook(template, data_only=False)
    best = None
    for name in wb.sheetnames:
        ws = wb[name]
        label_col, child_col = _pick_label_columns(ws)
        rows = _rows_text(ws, label_col, child_col)
        if not rows:
            continue
        det = _detect(ws, rows)
        hits = len(det["rows"])
        if best is None or hits > best[1]:
            best = (name, hits, det, ws, label_col, child_col)
    if best is None:
        wb.close()
        raise ConfigError(f"模板里没有可用 sheet: {template}")
    sheet, hits, det, ws, label_col, child_col = best

    label_texts = {
        norm(ws.cell(r, label_col).value)
        for r in det["rows"].values()
        if ws.cell(r, label_col).value not in (None, "")
    }
    not_project = {norm(v) for v in NOT_PROJECT}
    header_row = first_col = last_col = None
    scan_start = max(1, label_col + 1)
    for r in range(1, min(ws.max_row, 12) + 1):
        filled = [c for c in range(scan_start, min(ws.max_column, 60) + 1)
                  if ws.cell(r, c).value not in (None, "")
                  and norm(ws.cell(r, c).value) not in label_texts
                  and norm(ws.cell(r, c).value) not in not_project]
        if len(filled) >= 2:
            header_row, first_col, last_col = r, filled[0], filled[-1]
            break
    if header_row is None:
        header_row, first_col, last_col = 2, 3, 8

    projects = [str(ws.cell(header_row, c).value).strip()
                for c in range(first_col, last_col + 1)
                if ws.cell(header_row, c).value not in (None, "")]
    # 锚点行的实际文字（写回配置时用它，比通用词更稳）
    labels = {}
    for key, r in det["rows"].items():
        txt = str(ws.cell(r, label_col).value).strip()
        if txt:
            labels[key] = [[txt]] if key == "date" else [txt]

    # 分组：先按常见词匹配；匹配不到就用结构推断
    # （在「不通过」和「待定」之间，B 列有文字且下面有子行的行）
    groups = list(det["groups"])
    if not groups:
        fail_row = det["rows"].get("fail")
        opt_row = det["rows"].get("optimize")
        rows_all = _rows_text(ws, label_col, child_col)
        if fail_row and opt_row:
            for i, (r, bs, _cs) in enumerate(rows_all):
                if not (fail_row < r < opt_row) or not bs:
                    continue
                nxt = rows_all[i + 1][0] if i + 1 < len(rows_all) else r + 2
                if any(child and (r < rr < nxt) for rr, _b, child in rows_all):
                    groups.append(bs)
    wb.close()
    return {
        "template": template,
        "sheet": sheet,
        "hits": hits,
        "header_row": header_row,
        "first_col": first_col,
        "last_col": last_col,
        "projects": projects,
        "labels": labels,
        "groups": groups,
        "label_col": get_column_letter(label_col),
        "child_col": get_column_letter(child_col),
    }


# =============================================================================
# 二、读样本数据：认出列名 / 状态值 / 任务家族 / 日期
# =============================================================================
def _sample_files(samples_dir: Path, patterns: list[str]) -> list[Path]:
    files: list[Path] = []
    for pat in patterns:
        files.extend(samples_dir.glob(pat))
    return sorted({p for p in files if p.is_file() and not p.name.startswith("~$")})


def analyse_samples(files: list[Path], cfg: dict, det: dict) -> dict:
    """从样本里统计：列能不能对上、状态值有哪些、任务家族有哪些、日期能不能抽到。"""
    import pandas as pd

    frames = []
    for f in files:
        try:
            raw, _ = read_source_file(f, cfg)
        except Exception as e:  # pragma: no cover
            print(f"   跳过 {f.name}: {e}")
            continue
        std, mapping = standardize(raw, cfg)
        std["_src"] = f.name
        frames.append(std)
    if not frames:
        return {"files": [], "rows": 0}
    df = pd.concat(frames, ignore_index=True)

    result_of = {
        "pass": {norm(x) for x in cfg["ingest"].get("result_pass", [])},
        "fail": {norm(x) for x in cfg["ingest"].get("result_fail", [])},
        "optimize": {norm(x) for x in cfg["ingest"].get("result_optimize", [])},
        "blank": {norm(x) for x in cfg["ingest"].get("result_blank", [])},
    }

    def bucket_of(value: str) -> str:
        t = norm(value)
        if not t:
            return "blank"
        for key, vals in result_of.items():
            if t in vals:
                return key
        # 用模板锚点行的文字做二次匹配（值本身常常就等于行标签）
        for key, specs in det["labels"].items():
            if key in STATE_KEYS:
                for spec in specs:
                    if norm(spec) in t or t in norm(spec):
                        return key
        return "unknown"

    values = Counter(str(v).strip() for v in df["result"].tolist())
    families = Counter()
    for desc, ttype in zip(df["task_desc"].tolist(), df["task_type"].tolist()):
        text = str(desc).strip() or str(ttype).strip()
        if not text:
            continue
        m = re.search(r"【(.*?)】", text)
        families[m.group(1) if m else text] += 1

    from .engine import parse_date_from_cell

    dated = 0
    for desc, dcol in zip(df["task_desc"].tolist(), df["date_col"].tolist()):
        if parse_date_from_cell(dcol) or parse_dates_from_text(desc, cfg, None):
            dated += 1

    cats = Counter()
    rsns = Counter()
    for v in df["category"].tolist():
        for part in split_multi(v):
            cats[part] += 1
    for v in df["reason1"].tolist():
        for part in split_multi(v):
            rsns[part] += 1

    return {
        "files": [p.name for p in files],
        "rows": len(df),
        "families": families,
        "values": values,
        "bucket_of": bucket_of,
        "date_coverage": (dated / len(df)) if len(df) else 0.0,
        "categories": cats,
        "reasons": rsns,
    }


# =============================================================================
# 三、生成配置
# =============================================================================
def build_config_dict(det: dict, stats: dict, answers: dict | None = None) -> dict:
    answers = answers or {}
    projects = det["projects"]
    labels = det["labels"]

    # --- 状态值：样本值 → pass/fail/optimize/blank ---
    buckets: dict[str, list[str]] = {k: [] for k in STATE_KEYS}
    auto_map: dict[str, str] = {}
    bucket_of = stats.get("bucket_of") or (lambda v: "unknown")
    for value in (stats.get("values") or {}):
        override = (answers.get("result_values") or {}).get(value)
        if override in STATE_KEYS:
            key = override
        elif not str(value).strip():
            key = "blank"          # 空值本来就是「未处理」
        else:
            key = bucket_of(value)
        if key not in STATE_KEYS:
            continue
        if str(value).strip():
            buckets[key].append(value)
        auto_map[value] = key
    for key in STATE_KEYS:
        if buckets[key]:
            continue
        # 没样本时退回中性默认
        buckets[key] = {
            "pass": ["通过", "合格"],
            "fail": ["不通过", "不合格"],
            "optimize": ["待定", "待处理"],
            "blank": ["未处理", "空白"],
        }[key]

    # --- 任务家族 → 模板项目 ---
    rules: list[dict] = []
    fam_answers = answers.get("families") or {}
    import difflib

    for fam, n in (stats.get("families") or {}).items():
        target = fam_answers.get(fam)
        if target == "":
            continue                      # 用户选择忽略
        if not target:
            # 1) 家族名包含模板项目名（或反过来）
            for p in sorted(projects, key=len, reverse=True):
                if norm(p) and (norm(p) in norm(fam) or norm(fam) in norm(p)):
                    target = p
                    break
            # 2) 相似度兜底
            if not target and projects:
                close = difflib.get_close_matches(fam, projects, n=1, cutoff=0.55)
                target = close[0] if close else None
        if target and target in projects:
            pattern = re.escape(fam)
            if not any(r["project"] == target and r["pattern"] == pattern for r in rules):
                rules.append({"pattern": pattern, "project": target})
    if not rules and projects:
        rules = [{"pattern": re.escape(projects[0]), "project": projects[0]}]

    # --- 分类/原因别名：值本身等于模板行名就不用写 ---
    aliases_cat: dict[str, str] = {}
    for cat in (stats.get("categories") or {}):
        if norm(cat) in {norm(g) for g in det["groups"]}:
            aliases_cat[cat] = cat
    aliases_reason: dict[str, str] = {}
    for rsn in (stats.get("reasons") or {}):
        for g in det["groups"]:
            if norm(rsn) == norm(g):
                break
        else:
            aliases_reason[rsn] = rsn

    return {
        "app": {"timezone": "Asia/Shanghai", "backup_before_write": True,
                "move_after_process": True},
        "paths": {
            "download_dir": "data/下载",
            "processed_dir": "data/已处理",
            "failed_dir": "data/失败",
            "template_excel": str(det["template"]).replace("\\", "/"),
            "output_dir": "输出",
            "log_dir": "日志",
            "backup_dir": "备份",
            "report_dir": "日报",
        },
        "excel": {
            "stat_sheet": det["sheet"],
            "detail_sheet": "明细",
            "header_row": det["header_row"],
            "project_first_col": get_column_letter(det["first_col"]),
            "label_col": det["label_col"],
            "child_label_col": det["child_col"],
            "labels": labels,
            "group_labels": det["groups"],
            "fallback_child_labels": list(DEFAULT_FALLBACK_CHILDREN),
            "fill_detail": True,
            "force_full_recalc": True,
            "no_date_text": "N/A",
        },
        "ingest": {
            "file_patterns": ["*.csv", "*.xlsx"],
            "header_scan_rows": 8,
            "columns": {
                "call_id": ["记录ID", "编号", "单号", "id"],
                "task_desc": ["记录说明", "任务说明", "说明", "任务名称"],
                "task_type": ["记录类型", "任务类型", "项目", "项目名称"],
                "result": ["结果", "状态", "处理结果", "result"],
                "category": ["分类", "问题分类", "一级分类"],
                "reason1": ["原因", "一级原因", "归因"],
                "reason2": ["二级原因", "细分原因"],
                "note": ["备注", "说明", "处理说明"],
                "review": ["复核", "复核结果"],
                "review_note": ["复核备注"],
                "date": ["数据日期", "日期", "时间", "统计日期"],
            },
            "result_pass": buckets["pass"],
            "result_fail": buckets["fail"],
            "result_optimize": buckets["optimize"],
            "result_blank": buckets["blank"],
            "volume_exclude_blank": True,
            "dedupe_scope": "file",
            "multi_value_policy": "split",
            "date_filter": "latest",
        },
        "project": {"rules": rules, "unmapped_report_samples": 10},
        "date": {
            "patterns": [
                {"pattern": "日期[^0-9]{0,10}(\\d{6})-(\\d{1,2})", "kind": "yymmdd_range"},
                {"pattern": "日期[^0-9]{0,10}(\\d{6})", "kind": "yymmdd"},
                {"pattern": "日期[^0-9]{0,10}(\\d{8})", "kind": "yyyymmdd"},
                {"pattern": "(\\d{4})-(\\d{1,2})-(\\d{1,2})", "kind": "ymd"},
                {"pattern": "(?<![\\d.．])(\\d{1,2})[.．](\\d{1,2})(?![\\d.．])", "kind": "md"},
            ],
            "default_year": None,
            "fallback": ["project_max", "global_max", "file_mtime"],
        },
        "clean": {
            "category_alias": aliases_cat,
            "reason_alias": aliases_reason,
            "reason_fallback": DEFAULT_FALLBACK_CHILDREN[0],
        },
        "report": {
            "title": "汇总日报",
            "top_n_reasons": 8,
            "include_source_files": True,
            "roles": dict(DEFAULT_ROLES),
        },
        "qa": {
            "pass_fail_sum_check": True,
            "breakdown_sum_check": True,
            "max_data_time_lag_days": 2,
            "required_projects": [],
            "blank_ratio_warn": 0.9,
            "blank_ratio_warn_by_project": {},
            "alert_file": "alert.log",
        },
    }, auto_map


def _print_scan_report(det: dict, stats: dict, auto_map: dict) -> None:
    print("=" * 78)
    print("模板侧")
    print("=" * 78)
    print(f"  sheet        : {det['sheet']}")
    print(f"  表头行       : {det['header_row']}")
    print(f"  项目列       : {get_column_letter(det['first_col'])}.."
          f"{get_column_letter(det['last_col'])}（{len(det['projects'])} 个）")
    print(f"  项目         : {', '.join(det['projects'])}")
    print(f"  锚点行命中   : {det['hits']}/5  {det['labels']}")
    print(f"  原因分组     : {', '.join(det['groups'])}")

    if not stats or not stats.get("rows"):
        print("\n没有提供样本数据，只生成了模板侧配置（可稍后 --scan 带 --samples 再跑一次）")
        return

    print("\n" + "=" * 78)
    print(f"样本侧（{len(stats['files'])} 个文件 / {stats['rows']} 行）")
    print("=" * 78)
    print("  结果值 → 归类（自动推断，可用 --wizard 或直接改配置修正）：")
    for value, n in (stats.get("values") or {}).items():
        key = auto_map.get(value, "未归类")
        print(f"    {n:>6} 行  {value!r:<16} → {STATE_LABELS_CN.get(key, key)}")
    cov = stats.get("date_coverage", 0.0)
    flag = "OK" if cov >= 0.95 else ("部分" if cov > 0 else "失败")
    print(f"  日期解析覆盖 : {cov:.0%}  [{flag}]")
    print("  任务家族 → 模板项目：")
    fams = stats.get("families") or {}
    for fam, n in fams.items():
        print(f"    {n:>6} 行  {fam[:52]}")

    unknown = [v for v in (stats.get("values") or {})
               if str(v).strip() and auto_map.get(v) in (None, "unknown")]
    if unknown:
        print("\n  !! 有结果值没能归类（会被当成「未处理」）：", unknown)
        print("     修正办法：python main.py --wizard 逐个指定，或改配置的 ingest.result_*")
    if cov < 0.95:
        print("  !! 有记录的日期抽不出来，日期过滤会保留它们；必要时补 date.patterns")


def scan(template: Path, samples_dir: Path | None, out_config: Path,
         interactive: bool = False, answers: dict | None = None) -> int:
    """自助扫描 / 人工自助的共同实现，产出 config.yaml。"""
    template = Path(template).expanduser()
    if not template.exists():
        print(f"!! 模板不存在: {template}")
        return 2

    try:
        det = detect_template(template)
    except ConfigError as e:
        print(f"!! 无法识别模板: {e}")
        return 2

    stats: dict = {}
    files: list[Path] = []
    if samples_dir:
        samples_dir = Path(samples_dir).expanduser()
        if not samples_dir.exists():
            print(f"!! 样本目录不存在: {samples_dir}")
            return 2
        files = _sample_files(samples_dir, ["*.csv", "*.xlsx", "*.xls"])
        print(f"读取样本: {samples_dir}（{len(files)} 个文件）")
        # 先用中性默认配置去读样本（列名候选都在默认值里）
        base, _ = build_config_dict(det, {})
        stats = analyse_samples(files, base, det)

    answers = answers or {}
    if interactive:
        answers = _ask(det, stats)

    cfg, auto_map = build_config_dict(det, stats, answers)
    _print_scan_report(det, stats, auto_map)

    out_config = Path(out_config)
    if out_config.exists():
        backup = out_config.with_name(
            f"{out_config.stem}_备份{datetime.now():%Y%m%d_%H%M%S}{out_config.suffix}")
        shutil.copy2(out_config, backup)
        print(f"\n已备份原配置 → {backup.name}")
    out_config.write_text(
        "# 由 report-by-excel 的适配向导生成；带 TODO 的地方按需手改\n"
        + dump_yaml_subset(cfg) + "\n",
        encoding="utf-8")
    print(f"\n已写出配置: {out_config}")

    # 自检：能不能用这份配置认出模板
    print("\n" + "-" * 78)
    try:
        from .engine import load_config

        wb_check = load_workbook(template)
        try:
            lay = resolve_layout(wb_check, load_config(out_config))
        finally:
            wb_check.close()
    except ConfigError as e:
        print(f"!! 生成后仍无法识别模板: {e}")
        print("   请按上面打印的锚点行，手工调整 excel.labels / excel.group_labels")
        return 1
    print(lay.describe())
    print("\n下一步：")
    print(f"  1. 改 {out_config} 的 paths.*（下载/输出/日志等目录）")
    print(f"  2. python main.py --inspect 某个源文件 --config {out_config}   ← 体检列名与项目映射")
    print(f"  3. python main.py --dry-run --config {out_config}")
    return 0


def _ask(det: dict, stats: dict) -> dict:
    """人工自助：只问自动推断不确定的点。"""
    answers: dict = {"result_values": {}, "families": {}}
    print("\n" + "=" * 78)
    print("人工确认（直接回车 = 采用自动推断）")
    print("=" * 78)
    if stats.get("values"):
        print("结果值归类：输入 p=通过 / f=不通过 / o=待定 / b=未处理 / s=跳过")
        auto_key = {"pass": "p", "fail": "f", "optimize": "o", "blank": "b"}
        bucket_of = stats.get("bucket_of") or (lambda v: "unknown")
        for value, n in stats["values"].items():
            guess = auto_key.get(bucket_of(value), "")
            raw = input(f"  [{n:>5} 行] {value!r:<18} 自动={guess or '?'} > ").strip().lower()
            if not raw and guess:
                continue
            if raw in ("s", ""):
                continue
            mapping = {"p": "pass", "f": "fail", "o": "optimize", "b": "blank"}
            if raw in mapping:
                answers["result_values"][value] = mapping[raw]
    fams = stats.get("families") or {}
    if fams:
        print("\n任务家族 → 项目（回车=自动匹配，输入项目名=指定，输入 - = 忽略）")
        for fam, n in fams.items():
            raw = input(f"  [{n:>5} 行] {fam[:44]:<44} > ").strip()
            if raw == "-":
                answers["families"][fam] = ""
            elif raw:
                answers["families"][fam] = raw
    return answers


def load_answers(path: Path) -> dict:
    """读 --answers 的 JSON（容忍 Windows 记事本/PowerShell 的 UTF-8 BOM）。"""
    if not path or not Path(path).exists():
        return {}
    text = Path(path).read_text(encoding="utf-8-sig")
    return json.loads(text) if text.strip() else {}


# 兼容旧命令：--init 模板.xlsx 等价于不带样本的扫描
def init_config(template: Path, config_path: Path) -> int:
    return scan(template, None, config_path)


# =============================================================================
# 四、模板改名体检（--remap）
# =============================================================================
def remap_report(cfg: dict, layout, source_dir: Path) -> int:
    """扫描源文件的「任务家族」和模板表头，指出对不上的地方并给出建议。

    典型场景：模板把某个项目列改了名，而 config 的 project.rules 还输出旧名字
    → 数据会落到不存在的列。这个命令把它变成可执行的一步。
    """
    import difflib

    from .engine import build_project_resolver

    if not source_dir.exists():
        print(f"!! 目录不存在: {source_dir}")
        return 2
    files = [p for p in sorted(source_dir.glob("*"))
             if p.is_file() and p.suffix.lower() in (".csv", ".xlsx", ".xls")]
    if not files:
        print(f"!! 目录里没有源文件: {source_dir}")
        return 2

    project_of = build_project_resolver(cfg)
    families: dict[str, int] = {}
    mapped: dict[str, str] = {}
    for f in files:
        try:
            raw, _ = read_source_file(f, cfg)
            std, _ = standardize(raw, cfg)
        except Exception as e:  # pragma: no cover
            print(f"   跳过 {f.name}: {e}")
            continue
        for desc, ttype in zip(std["task_desc"].tolist(), std["task_type"].tolist()):
            text = str(desc).strip()
            tt = str(ttype).strip()
            if not text and not tt:
                continue
            label_src = text or tt
            m = re.search(r"【(.*?)】", label_src)
            fam = m.group(1) if m else label_src
            families[fam] = families.get(fam, 0) + 1
            proj, _ = project_of({"task_desc": text, "task_type": tt})
            if proj:
                mapped[fam] = proj

    headers = list(layout.project_cols)
    used = set(mapped.values())
    missing_cols = [p for p in sorted(used) if p not in layout.project_cols]
    unused_cols = [h for h in headers if h not in used]

    print("=" * 78)
    print(f"扫描 {len(files)} 个文件，得到 {len(families)} 个任务家族")
    print("=" * 78)
    print(f"\n模板表头（{len(headers)} 个）:")
    for h in headers:
        print(f"   {h}" + ("" if h in used else "   ← 没有任何数据落进来"))

    if missing_cols:
        print(f"\n!! 规则映射到的列在模板里不存在（{len(missing_cols)} 个）:")
        for p in missing_cols:
            close = difflib.get_close_matches(p, headers, n=1, cutoff=0.5)
            hint = f"  → 模板里最接近: {close[0]}" if close else "  → 模板里没有相近的列"
            print(f"   {p}{hint}")

    if unused_cols:
        print(f"\n?? 模板里有列但没数据（{len(unused_cols)} 个）:")
        for h in unused_cols:
            close = difflib.get_close_matches(h, sorted(used), n=1, cutoff=0.5)
            print(f"   {h}" + (f"  ← 数据侧最接近: {close[0]}" if close else ""))

    print("\n各任务家族 → 落到的列:")
    for fam, n in sorted(families.items(), key=lambda kv: -kv[1]):
        proj = mapped.get(fam, "(认不出)")
        bad = proj != "(认不出)" and proj not in layout.project_cols
        print(f"   {n:>5} 行  【{fam}】 → {proj}" + ("   ⚠ 模板无此列" if bad else ""))

    if missing_cols or unused_cols:
        print("\n" + "=" * 78)
        print("建议：把 config 里 project.rules 的 project: 改成模板表头名")
        print("=" * 78)
        for p in missing_cols:
            close = difflib.get_close_matches(p, headers, n=1, cutoff=0.5)
            if close:
                print(f"   {p}  →  {close[0]}")
        print("\n改完再跑一次 --remap，直到没有 ⚠。")
        return 1
    print("\n✅ 所有任务家族都能落到模板列，无需改动。")
    return 0
