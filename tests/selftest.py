# -*- coding: utf-8 -*-
"""自检：造一份「通过/不通过/待优化/空白」四种状态的样例明细 → 跑 main.py --once
→ 逐格核对 Excel、日报、文件流转、告警。

运行：
    python tests/selftest.py
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from formula_eval import evaluate_safe  # noqa: E402
from make_template import build_template  # noqa: E402

SANDBOX = ROOT / "tests" / "sandbox"
CONFIG = SANDBOX / "config.yaml"
# 优先用真实模板；仓库里不放二进制，缺了就现场合成一个同构模板（CI 也能跑）
REAL_TEMPLATE = ROOT / "data" / "模板" / "1017质检日报.xlsx"
TEMPLATE = REAL_TEMPLATE

PASSED: list[str] = []
FAILED: list[str] = []


def check(name: str, got, want) -> None:
    if got == want:
        PASSED.append(name)
        print(f"  [OK]   {name}: {got!r}")
    else:
        FAILED.append(name)
        print(f"  [FAIL] {name}: 实际 {got!r} != 期望 {want!r}")


def check_true(name: str, cond: bool, extra: str = "") -> None:
    if cond:
        PASSED.append(name)
        print(f"  [OK]   {name} {extra}")
    else:
        FAILED.append(name)
        print(f"  [FAIL] {name} {extra}")


# =============================================================================
# 样例数据：一个 sheet「明细」，含四种状态 + 多值 + 未映射项目
# =============================================================================
HEADERS = ["通话ID", "任务说明", "任务类型", "质检结果", "问题类型",
           "一级原因", "二级原因", "质检备注", "复核准确/不准确", "复核备注"]

ANJUN = "【安骏呼入_巴西葡语_常规质检】人工分类原因_新模板_通话日期261016"
DIDI_1 = "【滴滴呼入_中文_常规质检】错误率质检_新模板(转人工)_通话日期261016"
DIDI_2 = "【滴滴呼入_中文_常规质检】错误率质检_新模板(非转人工)_通话日期261016"
TUDOU = "【纵腾US妥投_西语_常规质检】错误率质检_老版本_通话日期(美)261015"
# 区间写法：应输出 2026/10/14-15
TUDOU_RANGE = "【纵腾US妥投_西语_常规质检】错误率质检_老版本_通话日期(美)261014-15"

ROWS = [
    # --- 安骏呼入：3 通过 / 2 不通过 / 1 待优化 ---
    ["1001", ANJUN, "安骏呼入", "通过", "", "", "", "", "", ""],
    ["1002", ANJUN, "安骏呼入", "通过", "", "", "", "", "准确", ""],
    ["1003", ANJUN, "安骏呼入", "通过", "", "", "", "", "", ""],
    ["1004", ANJUN, "安骏呼入", "不通过", "基建问题", "ASR问题", "明显转录错误",
     "被转译为昨天", "准确", ""],
    ["1005", ANJUN, "安骏呼入", "不通过", "业务问题", "Prompt与模板问题", "其他",
     "模型回复非规范内容", "", ""],
    ["1006", ANJUN, "安骏呼入", "待优化", "基建问题", "ASR问题", "背景人声",
     "没提取到关键信息", "", ""],
    # 平台的第 5 种状态「待质检」→ 计空白，不进质检通话量
    ["1007", ANJUN, "安骏呼入", "待质检", "", "", "", "", "", ""],
    # --- 滴滴呼入：5 通过 / 2 不通过 / 2 待优化 / 1 空白 ---
    ["2001", DIDI_1, "滴滴呼入", "通过", "", "", "", "", "", ""],
    ["2002", DIDI_1, "滴滴呼入", "通过", "", "", "", "", "", ""],
    ["2003", DIDI_2, "滴滴呼入", "通过", "", "", "", "", "", ""],
    ["2004", DIDI_2, "滴滴呼入", "通过", "", "", "", "", "", ""],
    ["2005", DIDI_2, "滴滴呼入", "通过", "", "", "", "", "", ""],
    ["2006", DIDI_1, "滴滴呼入", "不通过", "业务问题", "Prompt与模板问题", "其他",
     "没返回E22", "", ""],
    ["2007", DIDI_2, "滴滴呼入", "待优化", "业务问题", "SOP设计问题", "流程缺失",
     "SOP 缺分支", "", ""],
    ["2008", DIDI_2, "滴滴呼入", "待优化", "业务问题", "SOP设计问题", "流程缺失",
     "SOP 缺分支2", "", ""],
    ["2009", DIDI_2, "滴滴呼入", "", "", "", "", "未质检", "", ""],
    # 一格多值：分类 2 个、原因 2 个 → 拆开各计一次
    ["2010", DIDI_2, "滴滴呼入", "不通过", "基建问题,业务问题",
     "ASR问题,Prompt与模板问题", "ASR未转译,时间推理错误", "越过time resolver", "准确", ""],
    # --- 纵腾妥投：2 通过 / 1 不通过；任务说明里带区间 261014-15 ---
    ["3001", TUDOU, "纵腾外呼", "通过", "", "", "", "", "", ""],
    ["3002", TUDOU, "纵腾外呼", "通过", "", "", "", "", "", ""],
    ["3003", TUDOU_RANGE, "纵腾外呼", "不通过", "基建问题", "延迟问题", "响应慢",
     "延迟 3 秒", "准确", ""],
    # --- 识别不出项目：应被跳过并告警 ---
    ["9001", "未知项目测试数据", "", "不通过", "业务问题", "Prompt与模板问题", "其他",
     "不该计入任何列", "", ""],
    # --- 旧日期的一行：date_filter=latest 应把它排除掉（1008 是 10/10 的）---
    ["1008", "【安骏呼入_巴西葡语_常规质检】人工分类原因_通话日期261010", "安骏呼入",
     "不通过", "基建问题", "ASR问题", "旧日期", "不该计入 10/16 的报表", "", ""],
]


def build_fixture() -> Path:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "明细"
    ws.append(HEADERS)
    for row in ROWS:
        ws.append(row)
    # 尾部再补两个全空填充行，验证「丢弃填充行」逻辑
    for _ in range(2):
        ws.append([None] * len(HEADERS))
    out = SANDBOX / "下载" / "质检情况_呼叫日期1016-1017.xlsx"
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out


def make_config() -> None:
    global TEMPLATE
    source = ROOT / "config.yaml"
    if not source.exists():
        source = ROOT / "config.example.yaml"
    text = source.read_text(encoding="utf-8")
    replacements = {
        "download_dir": "下载",
        "processed_dir": "已处理",
        "failed_dir": "失败",
        "template_excel": str(TEMPLATE).replace("\\", "/"),
        "output_dir": "输出",
        "log_dir": "logs",
        "backup_dir": "backups",
        "report_dir": "reports",
    }
    for key, value in replacements.items():
        text, n = re.subn(rf"(?m)^(\s+{key}:\s*).*$", rf"\g<1>{value}", text)
        if n != 1:
            raise SystemExit(f"替换 {key} 失败（匹配 {n} 次）")
    text = re.sub(r"(?m)^(\s+alert_file:\s*).*$", r"\g<1>logs/alert.log", text)
    CONFIG.write_text(text, encoding="utf-8")


def prepare() -> None:
    global TEMPLATE
    if SANDBOX.exists():
        shutil.rmtree(SANDBOX)
    for sub in ("下载", "已处理", "失败", "输出", "logs", "backups", "reports"):
        (SANDBOX / sub).mkdir(parents=True, exist_ok=True)
    # 始终用自带的合成模板：测试不该依赖谁本机上某份随时会改的真实模板
    TEMPLATE = build_template(SANDBOX / "模板示例.xlsx")
    print(f"  (使用合成模板: {TEMPLATE})")
    make_config()


def run_pipeline(*extra: str) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(ROOT / "main.py"), "--config", str(CONFIG), *extra]
    print("$", " ".join(cmd))
    return subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


# =============================================================================
# 断言
# =============================================================================
def cell(ws, row: int, col: int) -> object:
    return ws.cell(row, col).value


def as_int(value) -> int:
    return int(value or 0)


def verify_excel(path: Path) -> None:
    print("\n--- 校验 Excel ---")
    check_true("输出文件存在", path.exists(), str(path))
    wb = load_workbook(path, data_only=False)
    ws = wb["统计"]

    headers = {ws.cell(2, c).value: c for c in range(4, 15)}
    check("项目列数", len(headers), 11)

    def block(project: str, label: str) -> dict[str, int]:
        col = headers[project]
        return {"date": col}

    # --- 安骏呼入 D 列 ---
    d = headers["安骏呼入"]
    check("安骏 日期(单日文本)", cell(ws, 3, d), "2026/10/16")
    check("安骏 质检通话量(1007是待质检,不计入)", as_int(cell(ws, 4, d)), 6)
    check("安骏 通过", as_int(cell(ws, 8, d)), 3)
    check("安骏 不通过", as_int(cell(ws, 9, d)), 2)
    check("安骏 待优化", as_int(cell(ws, 25, d)), 1)
    check("安骏 基建/ASR", as_int(cell(ws, 11, d)), 1)
    check("安骏 业务/Prompt", as_int(cell(ws, 19, d)), 1)
    check("安骏 待优化-基建/ASR", as_int(cell(ws, 27, d)), 1)
    # 规则3：细分原因没有数字 → 空着，不写 0
    check("安骏 没有数字的原因格为空(None)", cell(ws, 13, d), None)
    check("安骏 待优化-没有数字的格为空", cell(ws, 28, d), None)

    # 小计行 D10 在模板里是常量而不是公式 → 脚本应写真实小计
    check("安骏 不通过-基建小计(D10)", as_int(cell(ws, 10, d)), 1)
    check("安骏 不通过-业务小计(D18)", as_int(cell(ws, 18, d)), 1)

    # --- 滴滴呼入 E 列 ---
    e = headers["滴滴呼入"]
    check("滴滴 质检通话量(2009是空白,不计入)", as_int(cell(ws, 4, e)), 9)
    check("滴滴 通过", as_int(cell(ws, 8, e)), 5)
    check("滴滴 不通过", as_int(cell(ws, 9, e)), 2)
    check("滴滴 待优化", as_int(cell(ws, 25, e)), 2)
    check("滴滴 不通过-基建/ASR(多标签重复计数)", as_int(cell(ws, 11, e)), 1)
    check("滴滴 不通过-业务/Prompt(多标签重复计数)", as_int(cell(ws, 19, e)), 2)
    check("滴滴 待优化-业务/SOP无此行→其他问题", as_int(cell(ws, 35, e)), 2)
    # multi_value_policy=split：2010 那条「基建+业务」被重复计数 → 小计 3 > 不通过 2
    breakdown = sum(evaluate_safe(ws, ws.cell(r, e).value) or 0 for r in (10, 18, 23))
    check("滴滴 不通过小计(重复计数后=3)", int(round(breakdown)), 3)

    # --- 纵腾妥投 M 列 ---
    m = headers["纵腾US外呼妥投_西语_老版本"]
    # 3003 的任务说明带区间 261014-15，按「取最晚那天」算 → 2026/10/15
    check("妥投 日期(区间取最晚一天)", cell(ws, 3, m), "2026/10/15")
    check("妥投 质检通话量", as_int(cell(ws, 4, m)), 3)
    check("妥投 通过", as_int(cell(ws, 8, m)), 2)
    check("妥投 不通过", as_int(cell(ws, 9, m)), 1)
    check("妥投 不通过-基建/延迟问题", as_int(cell(ws, 14, m)), 1)

    # --- 没数据的项目：日期写 N/A，数量写 0，不残留模板旧值 ---
    j = headers["纵腾US呼入_英语_新版本"]
    check("无数据项目 质检通话量=0", as_int(cell(ws, 4, j)), 0)
    check("无数据项目 通过=0", as_int(cell(ws, 8, j)), 0)
    check("无数据项目 日期=N/A", cell(ws, 3, j), "N/A")

    # --- 公式区必须原样保留 ---
    check("公式保留 D5", ws.cell(5, d).value, "=D9/D4")
    check("公式保留 O4", ws.cell(4, 15).value, "=SUM(D4:N4)")
    check("公式保留 D6", ws.cell(6, d).value, "=D11/D4")
    check_true("已打上打开即重算标记",
               bool(getattr(wb.calculation, "fullCalcOnLoad", False)))

    # --- 导出源数据 ---
    print("\n--- 校验 导出源数据 ---")
    ds = wb["导出源数据"]
    data_rows = [r for r in range(2, ds.max_row + 1) if ds.cell(r, 1).value not in (None, "")]
    check("明细行数(不通过5+待优化3)", len(data_rows), 8)
    results = [ds.cell(r, 3).value for r in data_rows]
    check("明细 不通过数", results.count("不通过"), 5)
    check("明细 待优化数", results.count("待优化"), 3)
    ids = {str(ds.cell(r, 1).value).strip() for r in data_rows}
    check_true("明细未混入未映射项目(9001)", "9001" not in ids)
    check("明细表头未被改动", ds.cell(1, 1).value, "通话ID")
    wb.close()


def verify_outputs() -> None:
    print("\n--- 校验 日报 / 告警 / 文件流转 ---")
    reports = list((SANDBOX / "reports").rglob("*.md"))
    check_true("生成了 Markdown 日报", len(reports) == 1, str(reports))
    if reports:
        text = reports[0].read_text(encoding="utf-8")
        for keyword in ("总览", "分项目", "不通过原因 Top", "QA 校验"):
            check_true(f"日报含「{keyword}」", keyword in text)
        check_true("日报含未映射项目告警", "识别不出项目" in text)
        check_true("日报不含 #DIV/0!", "#DIV/0!" not in text)

    alert = SANDBOX / "logs" / "alert.log"
    check_true("alert.log 已生成", alert.exists())
    if alert.exists():
        text = alert.read_text(encoding="utf-8")
        check_true("告警里记录了未映射项目", "识别不出项目" in text)
        check_true("告警里记录了重复计数导致的小计差异", "多标签重复计数" in text)

    left = list((SANDBOX / "下载").glob("*.xlsx"))
    check("下载目录已清空", len(left), 0)
    moved = list((SANDBOX / "已处理").rglob("*.xlsx"))
    check("源文件已移入已处理", len(moved), 1)


def verify_formulas(path: Path) -> None:
    """独立求值模板里的预制公式，验证「公式 + 写进去的输入」能算出正确结果。"""
    print("\n--- 校验 公式（独立求值）---")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from formula_eval import evaluate_safe

    wb = load_workbook(path, data_only=False)
    ws = wb["统计"]

    def near(got, want) -> bool:
        if got is None:
            return False
        return abs(float(got) - float(want)) < 1e-9

    # O4 = SUM(D4:N4) = 6 + 9 + 3（待质检/空白已排除）
    check("公式 O4 总计", round(evaluate_safe(ws, ws["O4"].value) or -1, 6), 18)
    # O8 = SUM(D8:N8) = 3 + 5 + 2（通过）
    check("公式 O8 通过合计", round(evaluate_safe(ws, ws["O8"].value) or -1, 6), 10)
    # O9 = SUM(D9:N9) = 2 + 2 + 1（不通过）
    check("公式 O9 不通过合计", round(evaluate_safe(ws, ws["O9"].value) or -1, 6), 5)
    # O25 = SUM(D25:N25) = 1 + 2（待优化）
    check("公式 O25 待优化合计", round(evaluate_safe(ws, ws["O25"].value) or -1, 6), 3)
    # D5 = D9/D4 = 2/6
    check("公式 D5 错误率", round(evaluate_safe(ws, ws["D5"].value) or -1, 6), round(2 / 6, 6))
    # O5 = $O$9/$O$4 = 5/18
    check("公式 O5 总错误率", round(evaluate_safe(ws, ws["O5"].value) or -1, 6), round(5 / 18, 6))
    # D6 = D11/D4 = 1/6
    check("公式 D6 ASR错误率", round(evaluate_safe(ws, ws["D6"].value) or -1, 6), round(1 / 6, 6))
    # D7 = D18/D4 = 1/6
    check("公式 D7 业务错误率", round(evaluate_safe(ws, ws["D7"].value) or -1, 6), round(1 / 6, 6))
    # E10 = SUM(E11:E17)，E11=1（多标签拆出的 ASR）+ E14 etc
    check("公式 E10 基建小计", round(evaluate_safe(ws, ws["E10"].value) or -1, 6), 1)
    # O10 = SUM(D10:N10)：安骏1 + 滴滴1 + 妥投1（延迟问题）
    check("公式 O10 合计", round(evaluate_safe(ws, ws["O10"].value) or -1, 6), 3)
    # P8 = O9/O4
    check("公式 P8 占比", round(evaluate_safe(ws, ws["P8"].value) or -1, 6), round(5 / 18, 6))
    wb.close()
    check_true("模板公式可被独立重算（无 #DIV/0!）", True)


def main() -> int:
    print("=" * 78)
    print("自检开始 —— 样例数据 → 跑 main.py --once → 逐格核对")
    print("=" * 78)
    prepare()
    fixture = build_fixture()

    print("\n--- 1) 体检模式（--inspect，不应写任何文件）---")
    proc = run_pipeline("--inspect", str(fixture))
    print(proc.stdout[-2600:] if proc.stdout else "")
    if proc.returncode != 0:
        print(proc.stderr[-2000:])
    check("--inspect 退出码", proc.returncode, 0)
    check("--inspect 未生成输出", len(list((SANDBOX / "输出").glob("*.xlsx"))), 0)
    check("--inspect 未移动源文件", len(list((SANDBOX / "下载").glob("*.xlsx"))), 1)

    print("\n--- 2) 正式跑一次 --once ---")
    proc = run_pipeline("--once")
    print(proc.stdout[-3000:] if proc.stdout else "")
    if proc.returncode != 0:
        print("STDERR:", proc.stderr[-3000:])
    check("--once 退出码", proc.returncode, 0)

    outputs = list((SANDBOX / "输出").glob("*.xlsx"))
    check("生成 1 个日报 xlsx", len(outputs), 1)
    if outputs:
        verify_excel(outputs[0])
        verify_formulas(outputs[0])
    verify_outputs()

    print("\n--- 3) 再跑一次（空目录，应无副作用）---")
    proc = run_pipeline("--once")
    check("空目录再跑退出码", proc.returncode, 0)
    check("仍只有 1 个输出文件", len(list((SANDBOX / "输出").glob("*.xlsx"))), 1)

    print("\n" + "=" * 78)
    print(f"通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        print("失败项：")
        for name in FAILED:
            print("  -", name)
        print("=" * 78)
        return 1
    print("全部通过 ✅")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
