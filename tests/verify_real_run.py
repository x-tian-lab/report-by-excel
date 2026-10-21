# -*- coding: utf-8 -*-
"""核对真实跑批产出的 Excel：输入区、原因小计、公式、明细行数。

不写死列号/行号：项目列、锚点行、总计列都按模板结构自动识别，
所以模板加列、加减原因行都不会让这个核对脚本误报。

用法：
    python tests/verify_real_run.py "质检日报_20261020.xlsx" [config.yaml]
"""

import sys
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))
from formula_eval import evaluate_safe  # noqa: E402
import excelreport.engine as eng  # noqa: E402

# ---------------------------------------------------------------- 找文件
if len(sys.argv) > 1:
    OUT = Path(sys.argv[1])
    if OUT.is_dir():
        cands = sorted([p for p in OUT.glob("质检日报_*.xlsx")
                        if not p.name.startswith("~$")],
                       key=lambda p: p.stat().st_mtime, reverse=True)
        if not cands:
            raise SystemExit(f"{OUT} 里没有 质检日报_*.xlsx")
        OUT = cands[0]
else:
    cands = sorted([p for p in (ROOT / "输出").glob("质检日报_*.xlsx")
                    if not p.name.startswith("~$")],
                   key=lambda p: p.stat().st_mtime, reverse=True)
    if not cands:
        raise SystemExit("用法: python tests/verify_real_run.py <质检日报_*.xlsx>")
    OUT = cands[0]

CFG_PATH = Path(sys.argv[2]) if len(sys.argv) > 2 else (ROOT / "config.yaml")
print("核对文件:", OUT)
print("使用配置:", CFG_PATH)

wb = load_workbook(OUT, data_only=False)
cfg = eng.load_config(CFG_PATH)
lay = eng.resolve_layout(wb, cfg)
ws = wb[lay.sheet]
projects = lay.project_cols
header_row = lay.header_row

# 总计列 = 最后一个项目列右边、表头含「总计/合计」的那一列
total_col = None
for c in range(max(projects.values()) + 1, ws.max_column + 1):
    txt = str(ws.cell(header_row, c).value or "")
    if "总计" in txt or "合计" in txt:
        total_col = c
        break
if total_col is None:
    raise SystemExit("找不到「总计」列")
TC = get_column_letter(total_col)
last_proj = get_column_letter(max(projects.values()))
print(f"识别: {len(projects)} 个项目列（{get_column_letter(min(projects.values()))}.."
      f"{last_proj}），总计列 {TC}\n")

FAIL = []


def check(name, got, want):
    ok = got == want
    print(f"  [{'OK' if ok else 'FAIL'}] {name}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok:
        FAIL.append(name)


def check_true(name, cond, extra=""):
    print(f"  [{'OK' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        FAIL.append(name)


def num(v):
    return v if isinstance(v, (int, float)) else 0


print("=== 每个项目：行内自洽 ===")
vol_tot = pas_tot = fail_tot = opt_tot = blank_tot = 0
for name, col in projects.items():
    vol = num(ws.cell(lay.volume_row, col).value)
    pas = num(ws.cell(lay.pass_row, col).value)
    fai = num(ws.cell(lay.fail_row, col).value)
    opt = num(ws.cell(lay.optimize_row, col).value)
    date_cell = ws.cell(lay.date_row, col).value
    sub_fail = int(round(sum(evaluate_safe(ws, ws.cell(g.row, col).value) or 0
                             for g in lay.fail_groups)))
    sub_opt = int(round(sum(evaluate_safe(ws, ws.cell(g.row, col).value) or 0
                            for g in lay.opt_groups)))
    print(f"{name:<26} 量={vol:>4} 通过={pas:>4} 不通过={fai:>3} 待优化={opt:>3} "
          f"日期={date_cell!r}")
    check_true(f"{name} 质检量 ≥ 通过+不通过+待优化", vol >= pas + fai + opt,
               f"{vol} vs {pas + fai + opt}")
    check_true(f"{name} 不通过小计 ≥ 不通过", sub_fail >= fai, f"{sub_fail} vs {fai}")
    check_true(f"{name} 待优化小计 ≥ 待优化", sub_opt >= opt, f"{sub_opt} vs {opt}")
    if vol:
        ok = isinstance(date_cell, str) and date_cell == "N/A" or (
            isinstance(date_cell, str)
            and __import__("re").fullmatch(
                r"\d{4}/\d{1,2}/\d{1,2}(-\d{1,2}|-\d{1,2}/\d{1,2})?", date_cell) is not None)
        check_true(f"{name} 日期为文本格式", bool(ok), repr(date_cell))
    else:
        check(f"{name} 无数据时日期=N/A", date_cell, "N/A")
    vol_tot += vol
    pas_tot += pas
    fail_tot += fai
    opt_tot += opt
    blank_tot += vol - (pas + fai + opt)

print("\n=== 合计 ===")
print(f"质检量={vol_tot} 通过={pas_tot} 不通过={fail_tot} 待优化={opt_tot} "
      f"待质检(差额)={blank_tot}")

# 10.19 那批验证过的口径断言（换日期不生效）
if "20261019" in OUT.stem:
    if projects.get("安骏呼入"):
        check("安骏 质检通话量 = 100（按文件去重）",
              ws.cell(lay.volume_row, projects["安骏呼入"]).value, 100)
    if projects.get("新石器外呼"):
        check("新石器 质检通话量 = 40（222-182 已扣待质检）",
              ws.cell(lay.volume_row, projects["新石器外呼"]).value, 40)
else:
    print(f"  (跳过 10.19 专属断言；当前文件 {OUT.stem})")

print(f"\n=== 公式求值（独立计算，总计列 {TC}） ===")
for label, row, want in (("总量合计", lay.volume_row, vol_tot),
                         ("通过合计", lay.pass_row, pas_tot),
                         ("不通过合计", lay.fail_row, fail_tot),
                         ("待优化合计", lay.optimize_row, opt_tot)):
    ref = f"{TC}{row}"
    got = evaluate_safe(ws, ws[ref].value)
    ok = got is not None and abs(float(got) - float(want)) < 1e-9
    print(f"  [{'OK' if ok else 'FAIL'}] 公式 {ref} {label} = {got}  (期望 {want})")
    if not ok:
        FAIL.append(f"{ref} {label}")

print("\n=== 公式是否被覆盖 ===")
sample_col = get_column_letter(min(projects.values()))
for ref in (f"{sample_col}5", f"{sample_col}6", f"{sample_col}7",
            f"{TC}{lay.volume_row}", f"{TC}5", f"{TC}{lay.pass_row}",
            f"{TC}{lay.fail_row}", f"{TC}{lay.optimize_row}"):
    v = ws[ref].value
    ok = isinstance(v, str) and v.startswith("=")
    print(f"  [{'OK' if ok else 'FAIL'}] {ref} 仍是公式: {v!r}")
    if not ok:
        FAIL.append(f"{ref} 公式被覆盖")

print("\n=== 导出源数据 ===")
ds_name = cfg["excel"].get("detail_sheet", "导出源数据")
if ds_name in wb.sheetnames:
    ds = wb[ds_name]
    rows = [r for r in range(2, ds.max_row + 1)
            if ds.cell(r, 1).value not in (None, "")]
    results = [ds.cell(r, 3).value for r in rows]
    print(f"  明细行数={len(rows)}  不通过={results.count('不通过')}  "
          f"待优化={results.count('待优化')}")
    check("明细行数 == 不通过+待优化", len(rows), fail_tot + opt_tot)
    check("明细不通过数", results.count("不通过"), fail_tot)
    check("明细待优化数", results.count("待优化"), opt_tot)
    check("明细表头保持", ds.cell(1, 1).value, "通话ID")
check("重算标记 fullCalcOnLoad", bool(getattr(wb.calculation, "fullCalcOnLoad", False)), True)

print("\n" + "=" * 60)
print(f"失败 {len(FAIL)} 项" + ("" if not FAIL else f": {FAIL}"))
sys.exit(1 if FAIL else 0)
