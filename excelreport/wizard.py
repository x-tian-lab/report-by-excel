# -*- coding: utf-8 -*-
"""适配新模板的向导：读一个 Excel 模板 → 生成 config.yaml 草稿 → 自检能否识别。

用法：
    python main.py --init "D:/某项目/日报模板.xlsx"
    python main.py --init "模板.xlsx" --config my_project.yaml

生成的是「能跑起来」的草稿：
  * 自动认出 sheet、项目表头行、项目列范围
  * 自动认出 日期行 / 质检量行 / 通过 / 不通过 / 待优化
  * 自动把 不通过、待优化 下面每个分组的子行抓出来
之后把 paths.* 改成自己的目录即可。识别不出来的地方会打印提示。
"""

from __future__ import annotations

import re
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

from .engine import (
    DEFAULT_FALLBACK_CHILDREN,
    DEFAULT_GROUP_LABELS,
    DEFAULT_LABELS,
    ConfigError,
    _label_hit,
    _spec_parts,
    norm,
    resolve_layout,
)

CANDIDATE_LABELS = {
    "date": [["时间", "日期"], ["日期"], ["时间"]],
    "volume": [["质检通话量"], ["质检量"], ["通话量"], ["总量"], ["数量"], ["量"]],
    "pass": ["通过", "合格", "成功"],
    "fail": ["不通过", "不合格", "失败", "未通过"],
    "optimize": ["待优化", "优化"],
}
CANDIDATE_GROUPS = list(DEFAULT_GROUP_LABELS) + [
    "基建问题", "业务问题", "体验问题", "技术问题", "服务问题", "其他问题",
]
# 表头里这些是「说明列 / 合计列」，不算项目
NOT_PROJECT = {
    "客户项目", "项目", "项目名称", "项目名", "指标", "统计项", "分类",
    "总计", "合计", "汇总", "小计", "总数", "total", "sum",
}


def _q(text: str) -> str:
    """YAML 里安全地写字面量。"""
    if text == "" or re.search(r"[:#\[\]{}&*!|>'\"%@`,\-]", text) or text.strip() != text:
        return "'" + text.replace("'", "''") + "'"
    return text


def _rows_text(ws) -> list[tuple[int, str, str]]:
    """(行号, B列文字, C列文字)"""
    out = []
    for r in range(2, ws.max_row + 1):
        b = ws.cell(r, 2).value
        c = ws.cell(r, 3).value
        bs = str(b).strip() if b is not None else ""
        cs = str(c).strip() if c is not None else ""
        if bs or cs:
            out.append((r, bs, cs))
    return out


def _formula_rows(ws, upto_col: int = 6) -> set[int]:
    """B..F 里有公式的行 = 计算行，不可能是输入行，识别时跳过。"""
    out: set[int] = set()
    for r in range(2, ws.max_row + 1):
        for c in range(2, upto_col + 1):
            v = ws.cell(r, c).value
            if isinstance(v, str) and v.startswith("="):
                out.add(r)
                break
    return out


def _detect(ws, rows: list[tuple[int, str, str]]) -> dict:
    """猜出各锚点行与分组：先精确相等，再子串；公式行不参与。"""
    skip = _formula_rows(ws)
    cand = [(r, bs) for r, bs, _ in rows if r not in skip]
    found: dict[str, int] = {}
    for key, specs in CANDIDATE_LABELS.items():
        parts = [_spec_parts(s) for s in specs]
        # 1) 完全相等（避免「错误率（不通过/质检量）」被当成「通过」）
        for r, bs in cand:
            nb = norm(bs)
            if any(len(p) == 1 and norm(p[0]) == nb for p in parts):
                found[key] = r
                break
        if key in found:
            continue
        # 2) 子串命中
        for r, bs in cand:
            if _label_hit(norm(bs), specs):
                found[key] = r
                break

    groups: list[str] = []
    for _, bs, _ in rows:
        nb = norm(bs)
        if any(norm(g) == nb for g in CANDIDATE_GROUPS) and bs not in groups:
            groups.append(bs)
    if not groups:
        groups = list(DEFAULT_GROUP_LABELS)
    return {"rows": found, "groups": groups, "formula_rows": sorted(skip)}


def _dump_sheet(ws) -> None:
    print(f"  [sheet] {ws.title!r}  最大行={ws.max_row} 最大列={ws.max_column}")
    for r, bs, cs in _rows_text(ws)[:40]:
        if bs or cs:
            print(f"    {r:>3} | B={bs[:28]:<28} | C={cs[:24]}")
    if ws.max_row > 42:
        print(f"    ... 还有 {ws.max_row - 42} 行")


def _yaml_label_item(spec) -> str:
    """把一条标签规则写成 YAML 列表项；多段时写成内联列表。"""
    parts = spec if isinstance(spec, (list, tuple)) else [spec]
    if len(parts) == 1:
        return f"        - {_q(str(parts[0]))}"
    inner = ", ".join(_q(str(p)) for p in parts)
    return f"        - [{inner}]"


def init_config(template: Path, config_path: Path) -> int:
    template = template.expanduser()
    if not template.exists():
        print(f"!! 模板不存在: {template}")
        return 2

    wb = load_workbook(template, data_only=False)
    print("=" * 78)
    print(f"模板: {template}")
    print(f"sheets: {wb.sheetnames}")
    print("=" * 78)

    # 选一个有「项目表头 + 行标签」特征的 sheet
    best = None
    for name in wb.sheetnames:
        ws = wb[name]
        rows = _rows_text(ws)
        if not rows:
            print(f"\n[{name}] 空表，跳过")
            continue
        det = _detect(ws, rows)
        hits = len(det["rows"])
        print(f"\n[{name}] 识别到 {hits}/5 个锚点行: "
              f"{ {k: v for k, v in det['rows'].items()} }")
        if best is None or hits > best[1]:
            best = (name, hits, det, ws)
    if best is None:
        print("!! 模板里没有可用的 sheet")
        return 2

    sheet, hits, det, ws = best
    print("\n" + "=" * 78)
    print(f"选中 sheet: {sheet!r}（命中 {hits}/5）")
    print("=" * 78)
    _dump_sheet(ws)

    # 项目表头行：找一行里有 >=2 个非空、且不是锚点标签的行
    header_row, first_col, last_col = None, None, None
    label_texts = {norm(v) for v in det["rows"]}
    not_project = {norm(v) for v in NOT_PROJECT}
    for r in range(1, min(ws.max_row, 12) + 1):
        filled = [c for c in range(2, min(ws.max_column, 60) + 1)
                  if ws.cell(r, c).value not in (None, "")
                  and norm(ws.cell(r, c).value) not in label_texts
                  and norm(ws.cell(r, c).value) not in not_project]
        if len(filled) >= 2:
            header_row = r
            first_col, last_col = filled[0], filled[-1]
            break
    if header_row is None:
        print("!! 找不到项目表头行，默认用第 2 行、D:N 列")
        header_row, first_col, last_col = 2, 4, 14

    projects = [str(ws.cell(header_row, c).value).strip()
                for c in range(first_col, last_col + 1)
                if ws.cell(header_row, c).value not in (None, "")
                and norm(ws.cell(header_row, c).value) not in not_project]
    print(f"\n项目表头行 = {header_row}，项目列 = "
          f"{get_column_letter(first_col)}..{get_column_letter(last_col)}，"
          f"共 {len(projects)} 个项目")
    print(f"  项目: {projects}")

    labels_yaml = []
    for key in ("date", "volume", "pass", "fail", "optimize"):
        if key in det["rows"]:
            r = det["rows"][key]
            text = str(ws.cell(r, 2).value).strip()
            labels_yaml.append(f"      {key}:")
            labels_yaml.append(_yaml_label_item(text))
        else:
            specs = DEFAULT_LABELS[key]
            labels_yaml.append(f"      # {key}: 没自动认出来，按默认值改")
            labels_yaml.append(f"      {key}:")
            for spec in specs:
                labels_yaml.append(_yaml_label_item(spec))

    group_lines = "\n".join(f"    - {_q(g)}" for g in det["groups"])
    child_lines = "\n".join(f"    - {_q(g)}" for g in DEFAULT_FALLBACK_CHILDREN)

    text = f"""# =============================================================================
# excel-template-report 配置（由 --init 自动生成，请核对带 TODO 的地方）
#   模板: {template.name}
#   生成时间: 见文件修改时间
# =============================================================================

app:
  timezone: Asia/Shanghai
  backup_before_write: true
  move_after_process: true

paths:
  # TODO 改成自己的目录
  download_dir: "data/下载"
  processed_dir: "data/已处理"
  failed_dir: "data/失败"
  template_excel: "{template.as_posix()}"
  output_dir: "输出"
  log_dir: "日志"
  backup_dir: "备份"
  report_dir: "日报"

# 模板结构：脚本靠标签定位，不写死行号
excel:
  stat_sheet: {_q(sheet)}
  detail_sheet: 导出源数据          # TODO 没有明细 sheet 就把 fill_detail 设为 false
  header_row: {header_row}
  project_first_col: {get_column_letter(first_col)}
  project_last_col: {get_column_letter(last_col)}
  label_col: B                      # 行标签在哪一列
  child_label_col: C                # 原因子行标签在哪一列
  labels:
{chr(10).join(labels_yaml)}
  group_labels:
{group_lines}
  fallback_child_labels:
{child_lines}
  fill_detail: true
  force_full_recalc: true
  no_date_text: N/A

# 源文件列名：按顺序匹配，找不到再做子串匹配
ingest:
  file_patterns:
    - '*.xlsx'
    - '*.csv'
  header_scan_rows: 8
  columns:
    call_id: [通话ID, 消息ID, ID, 编号, 流水号, 单号]
    task_desc: [任务说明, 任务名称, 任务, 任务描述]
    task_type: [任务类型, 项目, 项目名称, 业务类型]
    result: [质检结果, 审核结果, 结果, 审核状态, 状态]
    category: [问题类型, 一级分类, 问题分类]
    reason1: [一级原因, 原因, 归因, 失败原因]
    reason2: [二级原因, 子原因, 具体原因]
    note: [质检备注, 备注, 质检意见]
    review: [复核准确/不准确, 复核结果, 复核]
    review_note: [复核备注]
    date: [呼叫日期, 通话日期, 数据时间, 质检时间, 日期]
  result_pass: [通过, 审核通过, 成功, 合格, 是]
  result_fail: [不通过, 未通过, 审核不通过, 失败, 不合格, 否]
  result_optimize: [待优化, 优化, 建议优化, 待改进]
  result_blank: [待质检, 未质检, 待审核, 待处理]
  volume_exclude_blank: true
  dedupe_scope: file
  multi_value_policy: split

# 项目名映射：源文件里的「任务说明/任务类型」→ 模板表头项目名
# TODO 按 --inspect 的提示补规则
project:
  rules:
    - pattern: '{projects[0] if projects else "项目名"}'
      project: {_q(projects[0] if projects else "项目名")}

clean:
  category_alias: {{}}
  reason_alias: {{}}
  reason_fallback: 其他问题

qa:
  pass_fail_sum_check: true
  breakdown_sum_check: true
  max_data_time_lag_days: 2
  required_projects: []
  blank_ratio_warn: 0.9
  alert_file: alert.log

report:
  title: 日报
  top_n_reasons: 8
  include_source_files: true
"""
    config_path.write_text(text, encoding="utf-8")
    print(f"\n已写出配置草稿: {config_path}")

    # 立刻用引擎校验一遍
    print("\n" + "=" * 78)
    print("自检：用生成的配置解析模板")
    print("=" * 78)
    try:
        from .engine import load_config

        cfg = load_config(config_path)
        lay = resolve_layout(wb, cfg)
        print(lay.describe())
        print("\n✅ 模板结构识别通过。接下来：")
        print("   1. 核对 paths.* 五个目录")
        print("   2. 跑 python main.py --inspect 某个源文件  ← 补 project.rules / columns")
        print("   3. 跑 python main.py --dry-run 确认数字")
    except ConfigError as e:
        print(f"!! 仍无法识别: {e}")
        print("   按上面 dump 出来的行标签，改 excel.labels / excel.group_labels 再试")
        return 1
    finally:
        wb.close()
    return 0


# =============================================================================
# 模板改名自动发现（--remap）
# =============================================================================
def remap_report(cfg: dict, layout, source_dir: Path) -> int:
    """扫描源文件里的「任务说明家族」和模板表头，指出对不上的地方并给出建议规则。

    典型场景：模板把「纵腾呼入_英语_新版本」改成了「纵腾US呼入_英语_新版本」，
    而 config 的 project.rules 还输出旧名字 → 数据会落到不存在的列。
    """
    import difflib

    from .engine import read_source_file, standardize

    if not source_dir.exists():
        print(f"!! 目录不存在: {source_dir}")
        return 2

    files = [p for p in sorted(source_dir.glob("*"))
             if p.is_file() and p.suffix.lower() in (".csv", ".xlsx", ".xls")]
    if not files:
        print(f"!! 目录里没有源文件: {source_dir}")
        return 2

    project_of = _project_resolver(cfg)
    families: dict[str, int] = {}
    mapped: dict[str, str] = {}
    for f in files:
        try:
            raw, _ = read_source_file(f, cfg)
            std, _ = standardize(raw, cfg)
        except Exception as e:  # pragma: no cover
            print(f"   跳过 {f.name}: {e}")
            continue
        for desc in std["task_desc"].tolist():
            text = str(desc).strip()
            if not text:
                continue
            m = re.search(r"【(.*?)】", text)
            fam = m.group(1) if m else text
            families[fam] = families.get(fam, 0) + 1
            proj, _ = project_of({"task_desc": text, "task_type": ""})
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
        mark = "" if h in used else "   ← 没有任何数据落进来"
        print(f"   {h}{mark}")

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
            hint = f"  ← 数据侧最接近: {close[0]}" if close else ""
            print(f"   {h}{hint}")

    print("\n各任务家族 → 落到的列:")
    for fam, n in sorted(families.items(), key=lambda kv: -kv[1]):
        proj = mapped.get(fam, "(认不出)")
        bad = proj != "(认不出)" and proj not in layout.project_cols
        print(f"   {n:>5} 行  【{fam}】 → {proj}" + ("   ⚠ 模板无此列" if bad else ""))

    if missing_cols or unused_cols:
        print("\n" + "=" * 78)
        print("建议：把 config.yaml 的 project.rules 里这些 project: 值改成模板表头名")
        print("=" * 78)
        for p in missing_cols:
            close = difflib.get_close_matches(p, headers, n=1, cutoff=0.5)
            if close:
                print(f"   {p}  →  {close[0]}")
        print("\n改完再跑一次 --remap，直到没有 ⚠。")
        return 1
    print("\n✅ 所有任务家族都能落到模板列，无需改动。")
    return 0


def _project_resolver(cfg: dict):
    from .engine import build_project_resolver

    return build_project_resolver(cfg)
