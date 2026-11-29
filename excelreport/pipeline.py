# -*- coding: utf-8 -*-
"""流水线编排：bronze → silver → gold → checks → 输出 → 归档，并落一份血缘清单。

对应 Kedro 的 pipeline 概念：这里只做编排与记录，具体计算在 layers.py，
输出（Excel 模板 / Markdown 日报）在 adapter 里，互不牵扯。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path

from . import engine as eng
from .catalog import Catalog
from .contracts import RunManifest, file_sha256, new_run_id, text_sha256
from .layers import check_contracts, check_gold, clean, ingest, model

STAGES = ("bronze.ingest", "silver.clean", "gold.model", "checks", "render", "archive")


def run_batch(files: list[Path], cfg: dict, paths: dict[str, Path], layout,
              stamp: str, dry_run: bool = False, do_move: bool = True,
              config_path: Path | None = None) -> dict:
    """跑完整条流水线，返回 summary（含 manifest 路径）。"""
    t0 = time.time()
    raw_cfg_path = config_path or cfg.get("_config_path")
    cfg_path = Path(raw_cfg_path) if raw_cfg_path else None
    cfg_sha = ""
    if cfg_path is not None and cfg_path.is_file():
        cfg_sha = text_sha256(cfg_path.read_text(encoding="utf-8"))
    manifest = RunManifest(
        run_id=new_run_id(stamp),
        stamp=stamp,
        started_at=datetime.now().isoformat(timespec="seconds"),
        version=eng.VERSION,
        config_path=str(cfg_path) if cfg_path is not None else "",
        config_sha256=cfg_sha,
    )
    tpl = paths.get("template_excel")
    if tpl and tpl.exists():
        manifest.template = {
            "name": tpl.name,
            "sha256": file_sha256(tpl),
            "mtime": datetime.fromtimestamp(tpl.stat().st_mtime).isoformat(timespec="minutes"),
        }

    stats: dict = {}
    catalog = Catalog.from_config(cfg)

    # ---- 1/6 bronze ----
    t = time.time()
    logging.info("[1/6] bronze：读源文件（共 %d 个）…", len(files))
    batch = ingest(files, cfg, catalog)
    manifest.stage(STAGES[0], time.time() - t, files=len(files), rows=batch.rows)
    manifest.inputs = [
        {"name": f.name, "dataset": f.dataset, "rows": f.rows,
         "records": f.calls, "detail": f.detail, "sha256": f.sha256,
         "mtime": str(f.mtime or "")}
        for f in batch.files
    ]

    # ---- 2/6 silver ----
    t = time.time()
    logging.info("[2/6] silver：认列 / 归一 / 去重 / 日期过滤 …")
    silver = clean(batch, cfg, layout, stamp, stats)
    manifest.stage(STAGES[1], time.time() - t, rows=silver.rows,
                   dropped_blank=silver.dropped_blank,
                   dropped_duplicate=silver.dropped_duplicate,
                   date_filtered=silver.date_filtered)
    if silver.dropped_blank:
        logging.info("      丢弃 %d 行全空填充行", silver.dropped_blank)
    if silver.dropped_duplicate:
        logging.info("      折叠 %d 行重复（去重范围=%s）",
                     silver.dropped_duplicate, cfg["ingest"].get("dedupe_scope", "file"))
    if silver.date_filtered:
        logging.info("      日期过滤后剩 %d 行（原来 %d）",
                     silver.rows, silver.rows + silver.date_filtered)

    contract_checks = check_contracts(silver, batch)
    for c in contract_checks:
        manifest.add_check(c)
        # 只有 error 才阻断；warn（如个别文件被跳过）继续跑，但要留在清单里
        if not c.passed and c.severity == "error":
            raise ValueError(f"[{c.name}] {c.message}")

    # ---- 3/6 gold ----
    t = time.time()
    logging.info("[3/6] gold：维度建模 + 度量 …")
    cube = model(silver, cfg, layout, batch, stats)
    manifest.stage(STAGES[2], time.time() - t,
                   projects=len(cube.aggs), detail_rows=cube.detail_rows)

    # ---- 4/6 checks ----
    t = time.time()
    gold_checks = check_gold(cube, layout, cfg, stats)
    for c in gold_checks:
        manifest.add_check(c)
    errors = [c.message for c in manifest.checks if not c.passed and c.severity == "error"]
    warns = [c.message for c in manifest.checks if not c.passed and c.severity == "warn"]
    warns.extend(stats.get("date_filter", []))
    manifest.stage(STAGES[3], time.time() - t,
                   errors=len(errors), warnings=len(warns))
    logging.info("      校验：错误 %d / 提示 %d", len(errors), len(warns))

    summary = {
        "run_id": manifest.run_id,
        "files": [f["name"] for f in manifest.inputs],
        "dropped": silver.dropped_blank,
        "dup": silver.dropped_duplicate,
        "date_filtered": silver.date_filtered,
        "detail_rows": cube.detail_rows,
        "total_rows": silver.rows,
        "qa": {"errors": errors, "warnings": warns},
        "aggs": {p: a.volume(True) for p, a in cube.aggs.items() if a.n_rows},
        "gold_counts": {p: {"pass": a.n_pass, "fail": a.n_fail,
                             "optimize": a.n_optimize, "blank": a.n_blank}
                         for p, a in cube.aggs.items()},
        "rejected": silver.rejected,
        "sources": [
            {"file": f.name, "rows": f.rows, "calls": f.calls,
             "detail": f.detail, "dist": f.dist}
            for f in batch.files
        ],
        "manifest": str(_manifest_path(paths, stamp, manifest.run_id)),
    }
    if dry_run:
        summary["excel"] = None
        summary["report"] = None
        summary["manifest"] = None
        summary["manifest_data"] = manifest.to_dict()
        logging.info("空跑结束（未写文件），耗时 %.1f 秒", time.time() - t0)
        return summary

    # ---- 5/6 render ----
    t = time.time()
    logging.info("[4/6] 写入 Excel 模板 …")
    excel_path = eng.write_workbook(cube.aggs, cube.detail, layout, cfg, paths, stamp)
    logging.info("[5/6] 生成 Markdown 日报 …")
    stats["detail_rows"] = cube.detail_rows
    stats["calls_after_filter"] = silver.rows
    report_path = eng.write_report(cube.aggs, layout,
                                   {"errors": errors, "warnings": warns},
                                   cfg, paths, stamp, summary["sources"], stats)
    summary["excel"] = str(excel_path)
    summary["report"] = str(report_path)
    manifest.outputs = {"excel": str(excel_path), "report": str(report_path)}
    manifest.stage(STAGES[4], time.time() - t,
                   excel=str(excel_path.name), report=str(report_path.name))

    # 告警落盘
    if errors or warns:
        raw_alert = Path(str(cfg["qa"].get("alert_file", "alert.log")))
        alert = raw_alert if raw_alert.is_absolute() else paths["log_dir"] / raw_alert.name
        alert.parent.mkdir(parents=True, exist_ok=True)
        with alert.open("a", encoding="utf-8") as fh:
            for item in errors:
                fh.write(f"{datetime.now()} [ERROR] {stamp} {item}\n")
            for item in warns:
                fh.write(f"{datetime.now()} [WARN ] {stamp} {item}\n")

    # ---- 6/6 archive ----
    t = time.time()
    moved = 0
    if do_move and bool(cfg["app"].get("move_after_process", True)):
        logging.info("[6/6] 归档源文件到已处理 …")
        for f in batch.files:
            if f.name in silver.rejected_files:
                logging.warning("      跳过归档被拒文件（保留原位）: %s", f.name)
                continue
            if f.path.exists():
                eng.move_source(f.path, paths["processed_dir"])
                moved += 1
                logging.info("      已移入已处理: %s", f.name)
    manifest.stage(STAGES[5], time.time() - t, moved=moved)

    manifest.counts = {
        "files": len(batch.files), "bronze_rows": batch.rows,
        "silver_rows": silver.rows, "detail_rows": cube.detail_rows,
        "projects": len(cube.aggs), "moved": moved,
    }
    _write_manifest(manifest, paths, stamp, summary)
    logging.info("全部完成，耗时 %.1f 秒", time.time() - t0)
    return summary


def _manifest_path(paths: dict[str, Path], stamp: str, run_id: str) -> Path:
    base = paths.get("report_dir") or paths["log_dir"]
    return Path(base) / stamp / f"run-{run_id}.json"


def _write_manifest(manifest: RunManifest, paths: dict[str, Path],
                    stamp: str, summary: dict) -> None:
    try:
        path = _manifest_path(paths, stamp, manifest.run_id)
        manifest.save(path)
        logging.info("      血缘清单: %s", path)
    except OSError as e:  # pragma: no cover
        logging.warning("血缘清单写入失败（不影响产出）: %s", e)
