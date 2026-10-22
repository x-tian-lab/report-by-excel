# -*- coding: utf-8 -*-
"""生成一个与「汇总日报」同构的中性示例 Excel 模板。

用途有两个：
  1. 仓库里不放二进制模板，测试在缺模板时用它兜底（CI 也能跑）；
  2. 当别人想试这个工具时，可以先生成一份示例模板看结构。

    python tests/make_template.py  [输出路径]
"""

from __future__ import annotations

import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.utils import get_column_letter

PROJECTS = [
    "项目A", "项目B", "项目C", "项目D", "项目E", "项目F",
    "项目G", "项目H", "项目I", "项目J", "项目K",
]

# (行号, B列, C列)
ROWS = [
    (3, "数据日期", None),
    (4, "总量", None),
    (5, "错误率（不通过/总量）", None),
    (6, "（关注）分类一错误率", None),
    (7, "（关注）分类二错误率", None),
    (8, "通过", None),
    (9, "不通过", None),
    (10, "分类一", None),
    (11, None, "原因甲"),
    (12, None, "原因乙"),
    (13, None, "原因丙"),
    (14, None, "原因丁"),
    (15, None, "原因戊"),
    (16, None, "原因己"),
    (17, None, "其他"),
    (18, "分类二", None),
    (19, None, "原因庚"),
    (20, None, "原因辛"),
    (21, None, "原因壬"),
    (22, None, "其他"),
    (23, "分类三", None),
    (24, None, "其他"),
    (25, "待定", None),
    (26, "分类一", None),
    (27, None, "原因甲"),
    (28, None, "原因乙"),
    (29, None, "原因丙"),
    (30, None, "原因丁"),
    (31, None, "其他"),
    (32, "分类二", None),
    (33, None, "原因庚"),
    (34, None, "原因辛"),
    (35, None, "其他"),
]

DETAIL_HEADERS = ["记录ID", "记录说明", "结果", "分类", "一级原因",
                  "二级原因", "备注", "", "复核", "复核备注"]


def build_template(out: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "统计"

    ws["B2"] = "客户项目"
    cols = [4 + i for i in range(len(PROJECTS))]  # D..N
    for c, name in zip(cols, PROJECTS):
        ws.cell(2, c).value = name
    ws.cell(2, 15).value = "总计"          # O 列
    first, last = get_column_letter(cols[0]), get_column_letter(cols[-1])

    for row, b, c in ROWS:
        if b:
            ws.cell(row, 2).value = b
        if c:
            ws.cell(row, 3).value = c

    for c in cols:
        L = get_column_letter(c)
        # 比率行：公式
        ws[f"{L}5"] = f"={L}9/{L}4"
        ws[f"{L}6"] = f"={L}11/{L}4"
        ws[f"{L}7"] = f"={L}18/{L}4"
        # 分组小计：第一列故意留成常量（真实模板里就是常量），其余用公式
        if c == cols[0]:
            ws[f"{L}10"] = 0
            ws[f"{L}18"] = 0
        else:
            ws[f"{L}10"] = f"=SUM({L}11:{L}17)"
            ws[f"{L}18"] = f"=SUM({L}19:{L}22)"
        ws[f"{L}23"] = f"=SUM({L}24)"
        ws[f"{L}25"] = 0
        ws[f"{L}26"] = f"=SUM({L}27:{L}31)"
        ws[f"{L}32"] = f"=SUM({L}33:{L}35)"

    # 总计列与占比列（P8 故意指向 O9，与真实模板一致）
    for row in (4, 8, 9, 10, 18, 23, 25, 26, 32):
        ws[f"O{row}"] = f"=SUM({first}{row}:{last}{row})"
    ws["O5"] = "=$O$9/$O$4"
    ws["O6"] = "=O11/O4"
    ws["O7"] = "=O18/O4"
    ws["P8"] = "=O9/$O$4"
    for row in (9, 10, 11, 18, 19, 25, 26, 32):
        ws[f"P{row}"] = f"=O{row}/$O$4"

    detail = wb.create_sheet("导出源数据")
    for i, h in enumerate(DETAIL_HEADERS, start=1):
        if h:
            detail.cell(1, i).value = h

    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("示例模板.xlsx")
    print("已生成:", build_template(target))
