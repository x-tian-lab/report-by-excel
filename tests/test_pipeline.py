# -*- coding: utf-8 -*-
"""分层流水线的契约测试：bronze/silver/gold 的类型、计数守恒、血缘清单、校验分级。

跑：python tests/test_pipeline.py
"""

import json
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
from excelreport.catalog import Catalog, DatasetSpec  # noqa: E402
from excelreport.contracts import BronzeBatch, CheckResult, SilverTable  # noqa: E402

TMP = ROOT / "tests" / "sandbox_pipeline"
FAILS: list[str] = []


def check(name, got, want):
    ok = got == want
    print(f"  [{'OK' if ok else 'FAIL'}] {name}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok:
        FAILS.append(name)


def make_csv(path: Path, rows: list[list[str]]):
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows, columns=["记录ID", "记录说明", "结果", "分类", "原因"]).to_csv(
        path, index=False, encoding="utf-8-sig")


def main() -> int:
    import shutil

    shutil.rmtree(TMP, ignore_errors=True)
    from make_template import build_template

    tpl = build_template(TMP / "模板.xlsx")
    cfg = eng.load_config(ROOT / "tests" / "fixtures" / "config.test.yaml")
    for key, sub in (("download_dir", "下载"), ("processed_dir", "已处理"),
                     ("failed_dir", "失败"), ("output_dir", "输出"),
                     ("log_dir", "日志"), ("backup_dir", "备份"), ("report_dir", "日报")):
        cfg["paths"][key] = str(TMP / sub)
    cfg["paths"]["template_excel"] = str(tpl)
    cfg["_config_path"] = str(ROOT / "tests" / "fixtures" / "config.test.yaml")

    paths = {k: Path(v) for k, v in cfg["paths"].items()}
    wb = load_workbook(tpl)
    layout = eng.resolve_layout(wb, cfg)

    # 3 条记录：2 通过 + 1 不通过；另外一条重复 ID（应被去重）
    make_csv(TMP / "下载" / "导出_1.csv", [
        ["A1", "【项目A_常规检查】日期261021", "通过", "分类一", "原因甲"],
        ["A2", "【项目A_常规检查】日期261021", "通过", "分类一", "原因甲"],
        ["A3", "【项目A_常规检查】日期261021", "不通过", "分类一", "原因乙"],
        ["A3", "【项目A_常规检查】日期261021", "不通过", "分类一", "原因乙"],
    ])
    files = eng.collect_files(TMP / "下载", cfg)

    print("[数据集注册表]")
    cat = Catalog([DatasetSpec(name="ord", patterns=["导出_*.csv"]),
                   DatasetSpec(name="default")])
    check("按文件名命中数据集", cat.resolve(Path("导出_1.csv")).name, "ord")
    check("未命中回退 default", cat.resolve(Path("其他.csv")).name, "default")

    print("\n[分层契约]")
    from excelreport.layers import clean, ingest, model

    stats: dict = {}
    bronze = ingest(files, cfg, Catalog.from_config(cfg))
    check("bronze 是 BronzeBatch", isinstance(bronze, BronzeBatch), True)
    check("bronze 保留原始行数", bronze.rows, 4)
    check("bronze 记录出处列", "_source" in bronze.frames[0].columns, True)

    silver = clean(bronze, cfg, layout, "20261021", stats)
    check("silver 是 SilverTable", isinstance(silver, SilverTable), True)
    check("去重后剩 3 行", silver.rows, 3)
    check("去重计数", silver.dropped_duplicate, 1)

    cube = model(silver, cfg, layout, bronze, stats)
    check("gold 有 11 个项目格", len(cube.aggs), 11)
    check("项目A 通过", cube.aggs["项目A"].n_pass, 2)
    check("项目A 不通过", cube.aggs["项目A"].n_fail, 1)

    print("\n[整条流水线 + 血缘清单]")
    from excelreport.pipeline import run_batch

    dry_summary = run_batch(files, cfg, paths, layout, "20261021", dry_run=True)
    check("空跑不产出文件", dry_summary["excel"], None)
    check("空跑不落盘血缘清单", dry_summary["manifest"], None)
    check("空跑在内存保留清单摘要", bool(dry_summary["manifest_data"]["run_id"]), True)
    check("空跑目录无 run-*.json", list((TMP / "日报").rglob("run-*.json")), [])

    summary = run_batch(files, cfg, paths, layout, "20261021", dry_run=False, do_move=False)
    manifest_path = Path(summary["manifest"])
    check("正式运行写了血缘清单", manifest_path.exists(), True)
    doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    check("清单有 run_id", bool(doc["run_id"]), True)
    check("清单记录了 6 个阶段", len(doc["stages"]), 6)
    check("清单记录了输入指纹", len(doc["inputs"]), 1)
    check("输入有 sha256", len(doc["inputs"][0]["sha256"]), 16)
    check("模板有指纹", len(doc["template"].get("sha256", "")), 16)
    names = [c["name"] for c in doc["checks"]]
    check("校验包含计数守恒", "extract.rows_match_bronze" in names, True)
    check("校验包含项目映射", "gold.project_mapping_complete" in names, True)
    check("校验都有 severity",
          all(c["severity"] in ("error", "warn") for c in doc["checks"]), True)

    print("\n[校验分级]")
    c = CheckResult(name="x", severity="error", passed=False, message="m")
    check("error 会阻断", c.severity == "error" and not c.passed, True)

    wb.close()
    print("\n" + "=" * 60)
    if FAILS:
        print(f"失败 {len(FAILS)} 项: {FAILS}")
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
