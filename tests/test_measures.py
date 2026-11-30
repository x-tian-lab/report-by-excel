# -*- coding: utf-8 -*-
"""度量（measure）端到端测试：count / sum / count_distinct / avg / min / max。

对齐 dbt MetricFlow 与 Cube 的 measure 概念：每个状态桶可以配一个聚合方式，
写进模板的就是这个聚合值，而不是条数。

跑：python tests/test_measures.py
"""

import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import pandas as pd
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import excelreport.engine as eng  # noqa: E402

TMP = ROOT / "tests" / "sandbox_measures"
FAILS: list[str] = []


def check(name, got, want):
    ok = got == want
    print(f"  [{'OK' if ok else 'FAIL'}] {name}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok:
        FAILS.append(name)


def build_df(amount_key="金额"):
    rows = [
        # 项目A：通过 3 条（金额 100/200/300），不通过 2 条（50/50），待定 1 条（10）
        ("A1", "【项目A_常规检查】日期261021", "通过", "分类一", "原因甲", 100),
        ("A2", "【项目A_常规检查】日期261021", "通过", "分类一", "原因甲", 200),
        ("A3", "【项目A_常规检查】日期261021", "通过", "分类二", "原因丙", 300),
        ("A4", "【项目A_常规检查】日期261021", "不通过", "分类一", "原因乙", 50),
        ("A5", "【项目A_常规检查】日期261021", "不通过", "分类一", "原因乙", 50),
        ("A6", "【项目A_常规检查】日期261021", "待定", "分类一", "原因甲", 10),
        # 项目B：通过 1 条（金额 999）
        ("B1", "【项目B_常规检查】日期261021", "通过", "分类一", "原因甲", 999),
    ]
    return pd.DataFrame({
        "记录ID": [r[0] for r in rows],
        "记录说明": [r[1] for r in rows],
        "结果": [r[2] for r in rows],
        "分类": [r[3] for r in rows],
        "原因": [r[4] for r in rows],
        amount_key: [r[5] for r in rows],
    })


def run(measures: dict):
    """用给定度量配置跑一遍聚合，返回 项目A 的三个度量值。"""
    from make_template import build_template

    TMP.mkdir(parents=True, exist_ok=True)
    tpl = build_template(TMP / "模板.xlsx")
    cfg = eng.load_config(ROOT / "tests" / "fixtures" / "config.test.yaml")
    cfg["quantify"] = {"measures": measures}
    wb = load_workbook(tpl)
    layout = eng.resolve_layout(wb, cfg)
    std, _ = eng.standardize(build_df(), cfg)
    aggs = eng.aggregate(std, cfg, layout)
    wb.close()
    a = aggs["项目A"]
    return (a.value("pass", cfg), a.value("fail", cfg), a.value("optimize", cfg))


def main() -> int:
    print("度量：同一份数据，换 agg 就换出口径\n")

    print("[count（默认）]")
    check("项目A 通过/不通过/待定", run({}), (3, 2, 1))

    print("\n[sum]")
    got = run({"pass": {"agg": "sum", "expr": "金额"},
               "fail": {"agg": "sum", "expr": "金额"}})
    check("项目A 通过=金额合计", got[0], 600)
    check("项目A 不通过=金额合计", got[1], 100)
    check("项目A 待定=未配则回退 count", got[2], 1)

    print("\n[count_distinct]")
    got = run({"fail": {"agg": "count_distinct"}})
    check("项目A 不通过=不同记录数", got[1], 2)

    print("\n[avg / min / max]")
    check("avg", run({"pass": {"agg": "avg", "expr": "金额"}})[0], 200)
    check("min", run({"pass": {"agg": "min", "expr": "金额"}})[0], 100)
    check("max", run({"pass": {"agg": "max", "expr": "金额"}})[0], 300)

    print("\n[format]")
    check("int 取整", run({"pass": {"agg": "avg", "expr": "金额", "format": "int"}})[0], 200)
    check("float 保留两位",
          run({"pass": {"agg": "avg", "expr": "金额", "format": "float"}})[0], 200.0)

    print("\n[非法配置要报错]")
    for bad in ({"agg": "median"}, {"agg": "sum", "format": "usd"}):
        try:
            run({"pass": bad})
            print(f"  [FAIL] {bad} 没有被拒绝")
            FAILS.append(f"reject:{bad}")
        except eng.ConfigError as e:
            print(f"  [OK] 拒绝 {bad} → {str(e)[:52]}")

    print("\n" + "=" * 60)
    if FAILS:
        print(f"失败 {len(FAILS)} 项: {FAILS}")
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
