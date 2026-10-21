# -*- coding: utf-8 -*-
"""生成一个与「质检日报」同构的示例 Excel 模板。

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
    "安骏呼入", "滴滴呼入", "跨越外呼", "满帮外呼电销", "满帮外呼加企微", "新石器外呼",
    "纵腾US呼入_英语_新版本", "纵腾US外呼重派_英语_新版本", "纵腾US呼入_西语_老版本",
    "纵腾US外呼妥投_西语_老版本", "纵腾US外呼重派_西语_老版本",
]

# (行号, B列, C列)
ROWS = [
    (3, "最新质检的通话日期", None),
    (4, "质检通话量", None),
    (5, "错误率（不通过/质检量）", None),
    (6, "（关注）ASR问题错误率", None),
    (7, "（关注）业务问题错误率", None),
    (8, "通过", None),
    (9, "不通过", None),
    (10, "基建问题", None),
    (11, None, "ASR问题"),
    (12, None, "TTS问题"),
    (13, None, "打转问题"),
    (14, None, "延迟问题"),
    (15, None, "打断问题"),
    (16, None, "API调用问题"),
    (17, None, "其他问题"),
    (18, "业务问题", None),
    (19, None, "Prompt与模板问题"),
    (20, None, "SOP设计问题"),
    (21, None, "【纵腾专项】转人工"),
    (22, None, "其他问题"),
    (23, "体验问题", None),
    (24, None, "其他"),
    (25, "待优化", None),
    (26, "基建问题", None),
    (27, None, "ASR问题"),
    (28, None, "TTS问题"),
    (29, None, "打断问题"),
    (30, None, "打转问题"),
    (31, None, "其他问题"),
    (32, "业务问题", None),
    (33, None, "Prompt与模板问题"),
    (34, None, "【纵腾专项】转人工"),
    (35, None, "其他问题"),
]

DETAIL_HEADERS = ["通话ID", "任务说明", "质检结果", "问题类型", "一级原因",
                  "二级原因", "质检备注", "", "复核准确/不准确", "复核备注"]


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
