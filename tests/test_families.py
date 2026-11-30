# -*- coding: utf-8 -*-
"""任务家族快照测试：确保「记录说明里的项目名」都还能落到正确的模板列。

覆盖两类回归：
  1. 改了 project.rules 之后，某族任务不再落到预期的列（模板改名/规则顺序变了）
  2. 分类/原因的多标签书写顺序会影响计数（曾经某个原因被塞进「其他」）

跑：
    python tests/test_families.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import excelreport.engine as eng  # noqa: E402


def load_cfg():
    p = ROOT / "tests" / "fixtures" / "config.test.yaml"
    if not p.exists():
        raise SystemExit(f"找不到测试配置: {p}")
    return eng.load_config(p), str(p.relative_to(ROOT))


def main() -> int:
    cfg, cfg_name = load_cfg()
    snapshot = json.loads((ROOT / "tests" / "family_snapshot.json").read_text("utf-8"))
    families: dict[str, str] = snapshot["families"]
    resolve = eng.build_project_resolver(cfg)

    fails: list[str] = []
    print(f"用 {cfg_name} 校验 {len(families)} 个任务家族\n")
    for fam, expected in families.items():
        desc = f"【{fam}】_日期261020"
        got, _ = resolve({"task_desc": desc, "task_type": ""})
        ok = got == expected
        print(f"  [{'OK' if ok else 'FAIL'}] {fam:<30} → {got}"
              + ("" if ok else f"   期望 {expected}"))
        if not ok:
            fails.append(fam)

    # --- 原因落位：顺序无关 + 多分组重复计数 ---
    print("\n原因落位（构建最小模板行组，验证顺序无关）")
    groups = [
        eng.Group(label="分类一", row=10, children={"原因甲": 11, "原因乙": 12,
                                                   "原因丙": 13, "原因丁": 14,
                                                   "原因戊": 15, "原因己": 16,
                                                   "其他": 17}, fallback_row=17),
        eng.Group(label="分类二", row=18, children={"原因庚": 19, "原因辛": 20,
                                                   "原因壬": 21, "其他": 22},
                  fallback_row=22),
    ]
    cases = [
        ("分类二", "原因庚,原因甲", 2,
         {("分类二", "原因庚"), ("分类一", "原因甲")}),
        ("分类二", "原因甲,原因庚", 2,
         {("分类二", "原因庚"), ("分类一", "原因甲")}),
        ("分类一,分类二", "其他", 2,
         {("分类一", "其他"), ("分类二", "其他")}),
        ("分类二", "其他", 1, {("分类二", "其他")}),
        ("分类一", "原因乙", 1, {("分类一", "原因乙")}),
    ]
    for cats, rsns, want_n, want_set in cases:
        got = eng.resolve_reason_targets(groups, eng.split_multi(cats),
                                         eng.split_multi(rsns), {}, {})
        ok = len(got) == want_n and set(got) == want_set
        print(f"  [{'OK' if ok else 'FAIL'}] 分类={cats:<12} 原因={rsns:<26} → {got}")
        if not ok:
            fails.append(f"reason:{cats}/{rsns}")

    # --- 日期区间格式 ---
    import datetime as dt

    print("\n日期区间格式")
    for args, want in (((dt.date(2026, 10, 15), dt.date(2026, 10, 15)), "2026/10/15"),
                       ((dt.date(2026, 10, 14), dt.date(2026, 10, 15)), "2026/10/14-15"),
                       ((dt.date(2026, 10, 14), dt.date(2026, 11, 2)), "2026/10/14-11/2"),
                       ((dt.date(2026, 10, 14), dt.date(2027, 1, 2)), "2026/10/14-2027/1/2")):
        got = eng.format_date_range(*args)
        ok = got == want
        print(f"  [{'OK' if ok else 'FAIL'}] {args[0]}~{args[1]} → {got}")
        if not ok:
            fails.append(f"date:{args}")

    print("\n" + "=" * 60)
    if fails:
        print(f"失败 {len(fails)} 项: {fails}")
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
