# -*- coding: utf-8 -*-
"""规模基准：10 / 100 / 1000 个数据集，测运行时间与结果正确性。

做法
  1. 用 bench/schemas.py 的 6 个真实字段原型造文件（字段名来自公开数据集）；
  2. 每个批次跑一遍完整流水线（bronze → silver → gold → 校验 → 写 Excel）；
  3. 独立算一遍「应得」结果（纯 Python 计数），与流水线产出逐项比对；
  4. 输出 bench/report.md 与 bench/result.json。

用法
    python bench/run.py            # 跑 10 / 100 / 1000
    python bench/run.py 10 100     # 只跑指定批次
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
POOL = WORK / "pool"
ROWS_PER_FILE = (200, 600)
BUCKET_OF = {"fully paid": "pass", "0": "pass", "ok": "pass",
             "charged off": "fail", "1": "fail", "scrap": "fail",
             "current": "optimize", "stop": "optimize"}


def build_pool(n_files: int) -> list[dict]:
    """造 n_files 个文件（一次造到底，批次从这里切片，保证可比）。"""
    POOL.mkdir(parents=True, exist_ok=True)
    rnd = random.Random(20261022)
    metas: list[dict] = []
    for i in range(n_files):
        arch = ARCHETYPES[i % len(ARCHETYPES)]
        project = PROJECTS[i % len(PROJECTS)]
        n_rows = rnd.randrange(*ROWS_PER_FILE)
        path = POOL / f"{arch.name}_{i:05d}.csv"
        if path.exists():
            metas.append({"path": path, "arch": arch, "project": project,
                          "rows": n_rows})
            continue
        rows = generate(arch, n_rows, seed=i, project=project)
        pd.DataFrame(rows, columns=arch.columns).to_csv(
            path, index=False, encoding="utf-8-sig")
        metas.append({"path": path, "arch": arch, "project": project, "rows": n_rows})
    return metas


def make_cfg(n_files_label: str, files: list[Path]) -> dict:
    cfg = eng.load_config(ROOT / "tests" / "fixtures" / "config.test.yaml")
    for key, sub in (("download_dir", "下载"), ("processed_dir", "已处理"),
                     ("failed_dir", "失败"), ("output_dir", "输出"),
                     ("log_dir", "日志"), ("backup_dir", "备份"),
                     ("report_dir", "日报")):
        cfg["paths"][key] = str(WORK / n_files_label / sub)
    cfg["paths"]["template_excel"] = str(WORK / "模板.xlsx")
    cfg["_config_path"] = str(ROOT / "tests" / "fixtures" / "config.test.yaml")

    # 每个原型一份列名覆盖（这正是在测「上百个异构数据源」的能力）
    cfg["sources"] = [
        {"name": a.name, "patterns": [f"{a.name}_*.csv"],
         "columns": {k: v for k, v in a.columns_map.items()}}
        for a in ARCHETYPES
    ]
    # 结果词表合并（不同原型取值域不同，靠归一化匹配）
    ing = cfg["ingest"]
    ing["result_pass"] = ["通过", "合格", "完成", "是", "pass", "ok",
                          "fully paid", "0"]
    ing["result_fail"] = ["不通过", "不合格", "失败", "未通过", "fail", "scrap",
                          "charged off", "1"]
    ing["result_optimize"] = ["待定", "待处理", "需改进", "current", "stop"]
    ing["result_blank"] = ["未处理", "空白", ""]
    ing["date_filter"] = "off"   # 核对口径：不筛日期
    cfg["report"]["title"] = "基准报告"
    cfg["qa"]["blank_ratio_warn"] = 1.1
    return cfg


def ground_truth(metas: list[dict]) -> dict:
    """独立算应得结果：项目 -> {pass, fail, optimize}。不复用流水线代码。"""
    truth: dict[str, dict[str, int]] = {}
    for m in metas:
        arch = m["arch"]
        for row in generate(arch, m["rows"], seed=int(m["path"].stem.split("_")[-1]),
                            project=m["project"]):
            val = str(row.get("loan_status") or row.get("Class")
                      or row.get("status") or row.get("Machine failure")
                      or row.get("alarm") or "").strip().lower()
            bucket = BUCKET_OF.get(val, "blank")
            d = truth.setdefault(m["project"], {"pass": 0, "fail": 0,
                                                "optimize": 0, "blank": 0})
            d[bucket] += 1
    return truth


def run_one(n: int, metas: list[dict]) -> dict:
    files_meta = metas[:n]
    files = [m["path"] for m in files_meta]
    label = f"batch_{n}"
    cfg = make_cfg(label, files)
    paths = {k: Path(v) for k, v in cfg["paths"].items()}
    wb = load_workbook(cfg["paths"]["template_excel"])
    layout = eng.resolve_layout(wb, cfg)
    rows = sum(m["rows"] for m in files_meta)

    tracemalloc.start()
    t0 = time.perf_counter()
    summary = run_batch(files, cfg, paths, layout, "20261021", dry_run=False, do_move=False)
    elapsed = time.perf_counter() - t0
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    wb.close()

    truth = ground_truth(files_meta)
    got = summary.get("gold_counts", {})
    mismatches = []
    for project, want in truth.items():
        have = got.get(project, {})
        for bucket in ("pass", "fail", "optimize"):
            if int(have.get(bucket, 0)) != int(want[bucket]):
                mismatches.append(
                    f"{project}.{bucket}: 产出 {have.get(bucket, 0)} != 应得 {want[bucket]}")

    return {
        "batch": n,
        "files": len(files),
        "rows": rows,
        "seconds": round(elapsed, 2),
        "rows_per_sec": int(rows / elapsed) if elapsed else 0,
        "files_per_sec": round(len(files) / elapsed, 2) if elapsed else 0,
        "peak_mb": round(peak / 1024 / 1024, 1),
        "bronze_rows": summary.get("total_rows", 0) + summary.get("dup", 0)
        + summary.get("dropped", 0) + summary.get("date_filtered", 0),
        "silver_rows": summary.get("total_rows", 0),
        "deduped": summary.get("dup", 0),
        "blank_dropped": summary.get("dropped", 0),
        "date_filtered": summary.get("date_filtered", 0),
        "detail_rows": summary.get("detail_rows", 0),
        "rejected_files": len(summary.get("rejected", [])),
        "errors": len(summary["qa"]["errors"]),
        "warnings": len(summary["qa"]["warnings"]),
        "mismatches": mismatches,
        "excel": bool(summary.get("excel")),
        "manifest": summary.get("manifest", ""),
    }


def main(argv: list[str]) -> int:
    sizes = [int(x) for x in argv[1:]] or [10, 100, 1000]
    largest = max(sizes)
    WORK.mkdir(parents=True, exist_ok=True)
    if not (WORK / "模板.xlsx").exists():
        from make_template import build_template

        build_template(WORK / "模板.xlsx")

    print(f"准备数据集池（{largest} 个）…")
    t = time.perf_counter()
    metas = build_pool(largest)
    print(f"  生成/复用 {len(metas)} 个文件，耗时 {time.perf_counter() - t:.1f} 秒")

    results = []
    for n in sizes:
        print(f"\n=== 批次 {n} ===")
        r = run_one(n, metas)
        results.append(r)
        print(f"  文件 {r['files']} / 行 {r['rows']} → {r['seconds']} 秒、"
              f"{r['rows_per_sec']} 行/秒、峰值 {r['peak_mb']} MB")
        print(f"  去重 {r['deduped']}、丢空行 {r['blank_dropped']}、"
              f"日期过滤 {r['date_filtered']}、跳过文件 {r['rejected_files']}")
        print(f"  校验：错误 {r['errors']} / 提示 {r['warnings']}；"
              f"结果核对不一致 {len(r['mismatches'])} 项")

    out = WORK / "result.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n结果已写入 {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
