# -*- coding: utf-8 -*-
"""三个数据层：bronze（原样入库）→ silver（校验清洗）→ gold（维度建模）。

分层参照 Databricks 的 medallion 架构（bronze/silver/gold）：
  * bronze 只负责「读进来 + 记出处」，不做任何清洗，出问题能回到原文；
  * silver 负责「认列、归一、去重、按日期过滤」，并记录丢了什么、为什么丢；
  * gold  负责「维度建模 + 度量聚合」，产出可直接写进模板的立方体。

每层都只接收/返回 `contracts.py` 里定义的类型，便于单独测试和替换实现。
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from . import engine as eng
from .catalog import Catalog
from .contracts import (BronzeBatch, CheckResult, GoldCube, SilverTable,
                        SourceFile, file_sha256)


# =============================================================================
# bronze
# =============================================================================
def ingest(files: list[Path], cfg: dict, catalog: Catalog | None = None) -> BronzeBatch:
    """读源文件，原样保留 + 加上出处列。任何清洗都不在这里做。"""
    catalog = catalog or Catalog.from_config(cfg)
    batch = BronzeBatch()
    for path in files:
        spec = catalog.resolve(path)
        sub_cfg = catalog.cfg_for(path, cfg)
        try:
            raw, used = eng.read_source_file(path, sub_cfg)
        except Exception as e:
            # 单个数据集读不进来（缺结果列 / 格式怪）只跳过它，不中断整批
            batch.rejected.append(f"{path.name}: {e}")
            # 只详细打前 3 个，其余汇总 —— 上千个文件时逐条刷屏会淹掉真正的问题
            if len(batch.rejected) <= 3:
                logging.warning("      bronze 跳过 %s：%s", path.name, e)
            continue
        std, _mapping = eng.standardize(raw, sub_cfg)
        raw_cols = [str(c) for c in raw.columns]
        if isinstance(raw, pd.DataFrame):
            # 原地追加出处列，避免 raw.copy() 导致常驻双份 DataFrame 内存翻倍
            raw["_source"] = path.name
            raw["_row_no"] = range(1, len(raw) + 1)
            batch.frames.append(raw)
        batch.std_frames.append(std)
        batch.mappings.append(_mapping)
        batch.raw_columns.append(raw_cols)
        ids = std["call_id"].map(lambda v: str(v).strip())
        per_call = std[ids != ""].drop_duplicates(subset=["call_id"], keep="first")
        result_of = eng.build_result_mapper(cfg)
        dist = per_call["result"].map(result_of).value_counts().to_dict()
        batch.files.append(SourceFile(
            name=path.name,
            path=path,
            rows=len(std),
            calls=len(per_call),
            detail=int(dist.get("fail", 0) + dist.get("optimize", 0)),
            dist=", ".join(f"{eng.RESULT_LABELS.get(k, k)}={v}"
                           for k, v in sorted(dist.items())),
            mtime=datetime.fromtimestamp(path.stat().st_mtime).date(),
            dataset=spec.name,
            sha256=file_sha256(path),
        ))
        logging.info("      bronze %s（数据集 %s，%d 行）", path.name, spec.name, len(std))
    if len(batch.rejected) > 3:
        logging.warning("      bronze 共跳过 %d 个文件（前 3 个已列明，其余见校验清单）",
                        len(batch.rejected))
    return batch


# =============================================================================
# silver
# =============================================================================
def clean(batch: BronzeBatch, cfg: dict, layout, stamp: str,
          stats: dict) -> SilverTable:
    """认列 → 归一 → 去空行 → 去重 → 日期过滤，并记录每一步丢了多少。

    直接用 bronze 阶段已经标准化好的帧，不再把文件读第二遍
    （之前 ingest 与 clean 各读一次，1000 个文件时 I/O 翻倍）。
    """
    catalog = Catalog.from_config(cfg)
    frames: list[pd.DataFrame] = []
    mapping: dict[str, str] = {}
    rejected: list[str] = list(batch.rejected)
    rejected_files: set[str] = set()
    dropped_rejected_rows = 0
    for idx, src in enumerate(batch.files):
        std = batch.std_frames[idx].copy()
        if "result" not in batch.mappings[idx].values():
            # 单个数据集不符合契约不应该拖垮整批：跳过并记账被拒行数，最后由校验统一报告
            rejected.append(f"{src.name}: 找不到结果列（列={batch.raw_columns[idx][:8]}）")
            rejected_files.add(src.name)
            dropped_rejected_rows += len(std)
            continue
        mapping.update(batch.mappings[idx])
        std["_src"] = src.name
        frames.append(std)
    if not frames:
        raise ValueError("没有任何文件符合数据契约: " + "; ".join(rejected[:3]))

    df = pd.concat(frames, ignore_index=True, sort=False)

    # 1) 丢掉全空填充行（导出常在尾部补大量空行）
    blank = (df["call_id"].map(lambda v: not str(v).strip())
             & df["task_desc"].map(lambda v: not str(v).strip())
             & df["result"].map(lambda v: not str(v).strip()))
    dropped_blank = int(blank.sum())
    df = df[~blank].reset_index(drop=True)

    # 2) 同一记录的多行折叠成一条（去重范围可配）
    ids = df["call_id"].map(lambda v: str(v).strip())
    scope = str(cfg["ingest"].get("dedupe_scope", "file")).lower()
    subset = ["call_id", "_src"] if scope == "file" else ["call_id"]
    mask = pd.Series(False, index=df.index)
    has_id = ids != ""
    mask[has_id] = df[has_id].duplicated(subset=subset, keep="first")
    dropped_dup = int(mask.sum())
    if dropped_dup:
        df = df[~mask].reset_index(drop=True)
    df = df.drop(columns=["_src"])

    # 3) 只保留每项目最新一天（防昨天的导出混进来）
    before = len(df)
    df = eng.apply_date_filter(df, cfg, layout, stamp, stats)
    date_filtered = before - len(df)
    return SilverTable(df=df, dropped_blank=dropped_blank,
                       dropped_duplicate=dropped_dup,
                       date_filtered=date_filtered,
                       dropped_rejected_rows=dropped_rejected_rows,
                       mapping=mapping,
                       rejected=rejected,
                       rejected_files=rejected_files)


# =============================================================================
# gold
# =============================================================================
def model(silver: SilverTable, cfg: dict, layout, batch: BronzeBatch,
          stats: dict) -> GoldCube:
    """维度建模：项目 × 分类 × 原因 + 度量，产出写表所需的立方体。"""
    aggs = eng.aggregate(silver.df, cfg, layout, stats)
    newest = max([f.mtime for f in batch.files if f.mtime], default=None)
    notes = eng.fill_date_fallbacks(aggs, cfg, newest)
    detail = eng._prepare_detail(silver.df, cfg, layout)
    return GoldCube(aggs=aggs, detail=detail, date_notes=notes)


# =============================================================================
# checks（具名校验 + severity，参照 Great Expectations / Soda）
# =============================================================================
def check_contracts(silver: SilverTable, batch: BronzeBatch) -> list[CheckResult]:
    out: list[CheckResult] = []
    out.append(CheckResult(
        name="extract.rows_match_bronze", severity="error",
        passed=(silver.rows + silver.dropped_blank + silver.dropped_duplicate
                + silver.date_filtered + silver.dropped_rejected_rows == batch.rows),
        message=(f"silver {silver.rows} + 丢空行 {silver.dropped_blank} + 去重 "
                 f"{silver.dropped_duplicate} + 日期过滤 {silver.date_filtered} + 拒收行 "
                 f"{silver.dropped_rejected_rows} != bronze {batch.rows}")))
    out.append(CheckResult(
        name="silver.has_result_column", severity="error",
        passed="result" in silver.mapping.values(),
        message="没有认出结果列，无法归入任何状态"))
    out.append(CheckResult(
        name="silver.not_empty", severity="error", passed=silver.rows > 0,
        message="清洗后没有剩余数据"))
    no_key = "call_id" not in (silver.mapping or {}).values()
    out.append(CheckResult(
        name="silver.entity_key_present", severity="warn",
        passed=not no_key,
        message=("没有认出唯一键列，重复行无法去重，计数可能被放大" if no_key else "")))
    out.append(CheckResult(
        name="silver.files_match_contract", severity="warn",
        passed=not silver.rejected,
        message=(f"{len(silver.rejected)} 个文件不符合数据契约，已跳过"
                 if silver.rejected else ""),
        details=silver.rejected[:5]))
    return out


def check_gold(cube: GoldCube, layout, cfg: dict, stats: dict) -> list[CheckResult]:
    out: list[CheckResult] = []
    qa = cfg.get("qa", {})
    report = eng.run_qa(cube.aggs, layout, cfg, cube.date_notes)

    # 具名检查（结构化、便于机器判断）
    out.append(CheckResult(
        name="gold.status_sum_equals_rows", severity="error",
        passed=not [e for e in report["errors"] if "各状态之和" in e],
        message="; ".join(e for e in report["errors"] if "各状态之和" in e)))

    unmapped = stats.get("unmapped") or {}
    out.append(CheckResult(
        name="gold.project_mapping_complete", severity="error",
        passed=not unmapped,
        message=(f"{sum(unmapped.values())} 行识别不出项目，未计入任何列"
                 if unmapped else ""),
        details=[f"{k[:40]}×{v}" for k, v in
                 sorted(unmapped.items(), key=lambda kv: -kv[1])[:5]]))

    missing = stats.get("not_in_template") or {}
    out.append(CheckResult(
        name="gold.target_columns_exist", severity="error",
        passed=not missing,
        message=(f"{sum(missing.values())} 行归属到模板里不存在的列"
                 if missing else ""),
        details=[f"{k}×{v}" for k, v in sorted(missing.items())]))

    unknown = sum(a.n_unknown for a in cube.aggs.values())
    out.append(CheckResult(
        name="gold.result_values_known", severity="error",
        passed=unknown == 0,
        message=f"{unknown} 行结果值无法识别" if unknown else ""))

    blank_total = sum(a.n_blank for a in cube.aggs.values())
    ratio = float(qa.get("blank_ratio_warn", 1.1) or 1.1)
    total = sum(a.n_rows for a in cube.aggs.values()) or 1
    out.append(CheckResult(
        name="gold.blank_ratio_within_threshold", severity="warn",
        passed=blank_total / total <= ratio,
        message=(f"{blank_total}/{total} 行为空白或未处理（阈值 {ratio:.0%}）"
                 if blank_total else "")))

    # 其余 QA 文案（小计与总数差异、日期滞后、部分项目没数据…）原样保留，
    # 否则这些提示会在重构中悄悄消失。
    named = " ".join(c.message for c in out if c.message)
    for msg in report["errors"]:
        if msg and msg not in named:
            out.append(CheckResult(name="gold.qa_error", severity="error",
                                   passed=False, message=msg))
    for msg in report["warnings"]:
        if msg and msg not in named:
            out.append(CheckResult(name="gold.qa_warning", severity="warn",
                                   passed=False, message=msg))
    return out
