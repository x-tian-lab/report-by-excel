# -*- coding: utf-8 -*-
"""脏数据基准：10 个批次 × 10 种真实污染方式。

每种污染对应一类真实故障，而不是随机加噪声：

  1. dup_rows        重复上报：同一记录出现多行（平台按消息/明细导出）
  2. tail_blanks     导出尾部大量空行
  3. case_width      大小写 + 全角半角混用（OK / Ok / ＯＫ）
  4. title_rows      表头前有标题行、空行（多级表头）
  5. column_rename   列名被改成同义词/别名（结果 → 结果状态）
  6. whitespace      值里混入空格、制表符、不断行空格、零宽字符
  7. mixed_dates     同一批里混进昨天/前天的数据（最常见的口径事故）
  8. missing_column  整列缺失（结构性漂移）
  9. text_numbers    金额写成文本（千分位、货币符号）
 10. multi_value     一格多值，且分隔符不统一（，/、/;/|）

判定口径：除了「整列缺失」应当被单文件隔离跳过之外，其余 9 种污染
**都不应该改变最终计数** —— 这是对健壮性的硬要求。
"""

from __future__ import annotations

import json
import random
import shutil
import sys
import time
import tracemalloc
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "bench"))

import excelreport.engine as eng  # noqa: E402
from excelreport.pipeline import run_batch  # noqa: E402
from schemas import ARCHETYPES, LINE_COL, PROJECTS, generate  # noqa: E402

WORK = ROOT / "bench" / "work"
DIRTY = WORK / "dirty"
ROWS_PER_FILE = (200, 600)
BUCKET_OF = {"fully paid": "pass", "0": "pass", "ok": "pass",
             "charged off": "fail", "1": "fail", "scrap": "fail",
             "current": "optimize", "stop": "optimize"}
SEPS = ["，", "、", ";", "|", "/"]
POLLUTE_RATE = 0.30   # 每个批次里约三成文件被污染


# ---------------------------------------------------------------------------
# 十种污染
# ---------------------------------------------------------------------------
def p_dup_rows(rows, arch, rnd):
    out = []
    for r in rows:
        out.append(dict(r))
        if rnd.random() < 0.35:
            out.append(dict(r))          # 同一记录重复出现
    return out, arch.columns


def p_tail_blanks(rows, arch, rnd):
    out = [dict(r) for r in rows]
    for _ in range(rnd.randrange(20, 60)):
        out.append({c: "" for c in arch.columns})
    return out, arch.columns


def p_case_width(rows, arch, rnd):
    out = []
    for r in rows:
        d = dict(r)
        for c in arch.columns:
            v = d.get(c)
            if not isinstance(v, str) or not v:
                continue
            if c in _result_columns(arch):
                d[c] = rnd.choice([v.upper(), v.lower(), v.capitalize(),
                                   _to_fullwidth(v)])
        out.append(d)
    return out, arch.columns


def p_title_rows(rows, arch, rnd):
    return [dict(r) for r in rows], arch.columns


def p_column_rename(rows, arch, rnd):
    mapping = {}
    for c in arch.columns:
        if c == LINE_COL:
            mapping[c] = "所属项目"
        elif c in _result_columns(arch):
            mapping[c] = "结果状态"
        elif c == "id":
            mapping[c] = "记录编号"
        elif c == "UDI":
            mapping[c] = "记录编号"
        elif c in ("loan_amnt", "Amount", "value"):
            mapping[c] = "amt"
        elif c in ("grade", "Type", "sensor", "shift"):
            mapping[c] = "问题分类"
        elif c in ("purpose", "tag", "product_code", "alarm"):
            mapping[c] = "失败原因"
    out = [{mapping.get(k, k): v for k, v in r.items()} for r in rows]
    return out, [mapping.get(c, c) for c in arch.columns]


def p_whitespace(rows, arch, rnd):
    junk = ["\u00a0", "\u200b", "\t", "  "]
    out = []
    for r in rows:
        d = {}
        for k, v in r.items():
            if isinstance(v, str) and v:
                d[k] = rnd.choice(junk) + v + rnd.choice(junk)
            else:
                d[k] = v
        out.append(d)
    return out, arch.columns


def p_mixed_dates(rows, arch, rnd):
    """复制约 20% 的行，改成更早的日期、换新 ID —— 日期过滤应当把它们去掉。"""
    date_col = _date_column(arch)
    if not date_col:
        return [dict(r) for r in rows], arch.columns
    out = [dict(r) for r in rows]
    id_col = _id_column(arch)
    for i, r in enumerate(list(rows)):
        if rnd.random() >= 0.20:
            continue
        d = dict(r)
        d[date_col] = rnd.choice(["2026-10-20", "2026-10-19", "2026-10-19 08:00:00",
                                  "20261019", "2026/10/19"])
        if id_col:
            d[id_col] = f"{d.get(id_col)}-old{i}"
        out.append(d)
    return out, arch.columns


def p_missing_column(rows, arch, rnd):
    result_cols = _result_columns(arch)
    keep = [c for c in arch.columns if c not in result_cols]
    out = [{c: r[c] for c in keep} for r in rows]
    return out, keep


def p_text_numbers(rows, arch, rnd):
    money = [c for c in arch.columns if c in ("loan_amnt", "Amount", "value")]
    if not money:
        return [dict(r) for r in rows], arch.columns
    col = money[0]
    out = []
    for r in rows:
        d = dict(r)
        try:
            v = float(d[col])
        except (TypeError, ValueError):
            out.append(d)
            continue
        d[col] = rnd.choice([f"{v:,.2f}", f"￥{v:,.2f}", f"USD {v:,.2f}", f"'{v:.2f}"])
        out.append(d)
    return out, arch.columns


def p_multi_value(rows, arch, rnd):
    cats = [c for c in arch.columns if c in ("grade", "Type", "sensor", "shift")]
    if not cats:
        return [dict(r) for r in rows], arch.columns
    col = cats[0]
    out = []
    for r in rows:
        d = dict(r)
        v = str(d.get(col) or "")
        if v:
            d[col] = v + rnd.choice(SEPS) + rnd.choice(["分类一", "分类二", "其他"])
        out.append(d)
    return out, arch.columns


METHODS = [
    ("dup_rows", "重复上报（同一记录多行）", p_dup_rows, {}),
    ("tail_blanks", "导出尾部空行", p_tail_blanks, {}),
    ("case_width", "大小写 + 全角半角混用", p_case_width, {}),
    ("title_rows", "表头前有标题行", p_title_rows, {}),
    ("column_rename", "列名改成同义词", p_column_rename, {}),
    ("whitespace", "值里混入不可见字符", p_whitespace, {}),
    ("mixed_dates", "混进昨天/前天的数据", p_mixed_dates, {"date_filter": "latest"}),
    ("missing_column", "整个结果列缺失", p_missing_column, {}),
    ("text_numbers", "金额写成文本", p_text_numbers, {}),
    ("multi_value", "一格多值且分隔符不统一", p_multi_value, {}),
]


def _result_columns(arch) -> set[str]:
    return set(arch.columns_map.get("result") or [])


def _date_column(arch) -> str | None:
    d = arch.columns_map.get("date") or []
    return d[0] if d else None


def _id_column(arch) -> str | None:
    c = arch.columns_map.get("call_id") or []
    return c[0] if c else None


def _to_fullwidth(s: str) -> str:
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in s)


# ---------------------------------------------------------------------------
# 批次规模：至少 3 个 700~1000、3 个 100~300，其余随机
# ---------------------------------------------------------------------------
def pick_sizes(seed: int = 20261022) -> list[int]:
    rnd = random.Random(seed)
    high = [rnd.randint(700, 1000) for _ in range(3)]
    low = [rnd.randint(100, 300) for _ in range(3)]
    mid = [rnd.randint(301, 699) for _ in range(4)]
    sizes = high + low + mid
    rnd.shuffle(sizes)
    return sizes


# ---------------------------------------------------------------------------
# 生成 + 污染
# ---------------------------------------------------------------------------
def build_batch(method: str, pollute, n_files: int, seed: int) -> tuple[list[Path], dict]:
    out_dir = DIRTY / method
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    rnd = random.Random(seed)
    truth: dict[str, dict[str, int]] = {}
    files: list[Path] = []
    for i in range(n_files):
        arch = ARCHETYPES[i % len(ARCHETYPES)]
        project = PROJECTS[i % len(PROJECTS)]
        n_rows = rnd.randrange(*ROWS_PER_FILE)
        rows = generate(arch, n_rows, seed=seed * 1000 + i, project=project)
        # 干净数据统一到同一天：这样「混进更早日期」才有确定的期望值
        date_col = _date_column(arch)
        if date_col:
            for row in rows:
                row[date_col] = "2026-10-21"

        # 只污染一部分文件（真实情况：同一个导出任务里少数几份出问题）
        polluted = rnd.random() < POLLUTE_RATE
        # 期望值：整列缺失的文件会被隔离跳过，所以这些行不该计入期望；
        # 无唯一键 + 重复上报时，后面按污染后的行数单独算，这里不能先加一遍
        skip_clean = polluted and (
            method == "missing_column"
            or (method == "dup_rows" and not _id_column(arch)))
        if not skip_clean:
            for row in rows:
                val = _result_value(arch, row)
                bucket = BUCKET_OF.get(str(val).strip().lower(), "blank")
                d = truth.setdefault(project, {"pass": 0, "fail": 0, "optimize": 0})
                if bucket in d:
                    d[bucket] += 1

        if polluted:
            rows, cols = pollute(rows, arch, rnd)
            # 没有唯一键的原型（如 UCI 信用卡欺诈）无法去重，重复行会真的放大计数，
            # 这是能力边界而非缺陷 —— 期望值按污染后的行数算。
            if method == "dup_rows" and not _id_column(arch):
                have = truth.setdefault(project, {"pass": 0, "fail": 0, "optimize": 0})
                for row in rows:
                    val = _result_value(arch, row)
                    bucket = BUCKET_OF.get(str(val).strip().lower(), "blank")
                    if bucket in have:
                        have[bucket] += 1
        else:
            cols = arch.columns
        path = out_dir / f"{arch.name}_{i:05d}.csv"
        pd.DataFrame(rows, columns=cols).to_csv(path, index=False,
                                                encoding="utf-8-sig")
        if method == "title_rows" and polluted:
            body = path.read_text(encoding="utf-8-sig")
            path.write_text("导出结果（内部）\n\n" + body, encoding="utf-8-sig")
        files.append(path)
    return files, truth


def _result_value(arch, row):
    for col in (arch.columns_map.get("result") or []):
        if col in row:
            return row[col]
    return ""


def make_cfg(label: str, overrides: dict) -> dict:
    cfg = eng.load_config(ROOT / "tests" / "fixtures" / "config.test.yaml")
    base = WORK / "dirty" / label
    for key, sub in (("download_dir", "下载"), ("processed_dir", "已处理"),
                     ("failed_dir", "失败"), ("output_dir", "输出"),
                     ("log_dir", "日志"), ("backup_dir", "备份"),
                     ("report_dir", "日报")):
        cfg["paths"][key] = str(base / sub)
    cfg["paths"]["template_excel"] = str(WORK / "模板.xlsx")
    cfg["_config_path"] = str(ROOT / "tests" / "fixtures" / "config.test.yaml")
    cfg["sources"] = [{"name": a.name, "patterns": [f"{a.name}_*.csv"],
                       "columns": dict(a.columns_map)} for a in ARCHETYPES]
    ing = cfg["ingest"]
    ing["result_pass"] = ["通过", "合格", "完成", "是", "pass", "ok", "fully paid", "0"]
    ing["result_fail"] = ["不通过", "不合格", "失败", "未通过", "fail", "scrap",
                          "charged off", "1"]
    ing["result_optimize"] = ["待定", "待处理", "需改进", "current", "stop"]
    ing["result_blank"] = ["未处理", "空白", ""]
    ing["date_filter"] = overrides.get("date_filter", "off")
    cfg["qa"]["blank_ratio_warn"] = 1.1
    return cfg


def run_one(key: str, label: str, pollute, n_files: int, seed: int) -> dict:
    files, truth = build_batch(key, pollute, n_files, seed)
    cfg = make_cfg(key, dict(next(m[3] for m in METHODS if m[0] == key)))
    paths = {k: Path(v) for k, v in cfg["paths"].items()}
    wb = load_workbook(cfg["paths"]["template_excel"])
    layout = eng.resolve_layout(wb, cfg)

    tracemalloc.start()
    t0 = time.perf_counter()
    summary = run_batch(files, cfg, paths, layout, "20261021",
                        dry_run=False, do_move=False)
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    wb.close()

    got = summary.get("gold_counts", {})
    mismatches = []
    for project, want in truth.items():
        have = got.get(project, {})
        for bucket in ("pass", "fail", "optimize"):
            if int(have.get(bucket, 0)) != int(want[bucket]):
                mismatches.append(
                    f"{project}.{bucket}: {have.get(bucket, 0)} != {want[bucket]}")

    # text_numbers：额外抽检文本金额（千分位/货币符号/前导撇号）实际可解析为有限浮点
    if key == "text_numbers":
        sample_vals = ["1,234.56", "￥1,234.56", "USD 1,234.56", "'1234.56"]
        for raw_v in sample_vals:
            parsed = eng._parse_numeric_scalar(raw_v)
            if parsed is None or abs(parsed - 1234.56) > 1e-6:
                mismatches.append(f"text_numbers parse({raw_v!r}) = {parsed!r}")

    # multi_value：额外校验全部 5 种分隔符（含 | 和 /）均能拆分并落位
    if key == "multi_value":
        for sep in SEPS:
            parts = eng.split_multi(f"分类一{sep}分类二")
            if parts != ["分类一", "分类二"]:
                mismatches.append(f"multi_value split({sep!r}) = {parts!r}")

    return {
        "method": key,
        "label": label,
        "files": len(files),
        "rows": summary.get("bronze_rows", 0),
        "rows_in": _count_rows(files),
        "seconds": round(elapsed, 2),
        "peak_mb": round(peak / 1024 / 1024, 1),
        "silver_rows": summary.get("total_rows", 0),
        "deduped": summary.get("dup", 0),
        "blank_dropped": summary.get("dropped", 0),
        "date_filtered": summary.get("date_filtered", 0),
        "rejected_files": len(summary.get("rejected", [])),
        "rejected_sample": (summary.get("rejected") or [""])[0][:80],
        "errors": len(summary["qa"]["errors"]),
        "warnings": len(summary["qa"]["warnings"]),
        "mismatches": mismatches,
        "expected_skip": key == "missing_column",
    }


def _count_rows(files: list[Path]) -> int:
    n = 0
    for f in files:
        try:
            n += sum(1 for _ in f.open("r", encoding="utf-8-sig")) - 1
        except OSError:
            pass
    return max(n, 0)


def main(argv: list[str]) -> int:
    only = argv[1:] or None
    sizes = pick_sizes()
    WORK.mkdir(parents=True, exist_ok=True)
    if not (WORK / "模板.xlsx").exists():
        from make_template import build_template

        build_template(WORK / "模板.xlsx")

    # 先写尺寸表，便于核对配比
    plan = [{"method": m[0], "label": m[1], "files": sizes[i]}
            for i, m in enumerate(METHODS)]
    (WORK / "dirty_plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    print("批次规模：", ", ".join(f"{p['method']}={p['files']}" for p in plan))
    hi = sum(1 for p in plan if 700 <= p["files"] <= 1000)
    lo = sum(1 for p in plan if 100 <= p["files"] <= 300)
    print(f"  700~1000 的批次：{hi} 个（要求 ≥3）；100~300 的批次：{lo} 个（要求 ≥3）")

    results = []
    for i, (key, label, pollute, _ov) in enumerate(METHODS):
        if only and key not in only:
            continue
        print(f"\n=== [{i + 1}/10] {key}（{label}）{sizes[i]} 个文件 ===")
        r = run_one(key, label, pollute, sizes[i], seed=20261022)
        results.append(r)
        print(f"  输入 {r['rows_in']} 行 → silver {r['silver_rows']} 行，"
              f"{r['seconds']} 秒，跳过 {r['rejected_files']} 个文件")
        print(f"  去重 {r['deduped']}、丢空行 {r['blank_dropped']}、"
              f"日期过滤 {r['date_filtered']}；校验 错误 {r['errors']} / 提示 {r['warnings']}")
        if r["mismatches"]:
            print(f"  结果核对：{len(r['mismatches'])} 项不一致")
            for m in r["mismatches"][:3]:
                print(f"     {m}")
        else:
            print("  结果核对：一致")

    out = WORK / "dirty.json"
    if only:
        old = json.loads(out.read_text(encoding="utf-8")) if out.exists() else []
        keep = [x for x in old if x["method"] not in only]
        results = keep + results
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已写入 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
