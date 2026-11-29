# -*- coding: utf-8 -*-
"""每日 case 总结（纯文本日报导出，供运营发群并与 ``quant`` 中间层逐项对账）。

核心口径与 :mod:`quant.parsing` / :mod:`quant.ingest` 保持逐字一致：
1. 同一项目内按 ``(通话ID, 任务说明)`` 去重；
2. 状态分四档：通过 / 不通过 / 待优化 / 待质检；质检量 = 通过 + 不通过 + 待优化；
3. 分类按 ``,，;；、|/`` 拆，含「业务」或「体验」→ 业务问题，含「基建」→ 基建问题；
4. 一级原因先按语义归边，再按分类对位，分类有填但原因未落位时补兜底原因；
5. 输出目录遵循 ``<root>/<YYMMDD>/每日case总结/原始数据/<项目>/``，同时落地标准化 CSV
   与 ``每日case总结_<项目>_<YYMMDD>.txt``，可直接接入 ``python -m quant ingest`` 对账。
"""

from __future__ import annotations

import csv
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import engine as eng

CAT_BUSINESS = "业务问题"
CAT_INFRA = "基建问题"
RESULT_PASS = "通过"
RESULT_FAIL = "不通过"
RESULT_OPT = "待优化"
RESULT_PENDING = "待质检"

_INFRA_HINTS = ("asr", "延时", "延迟", "打转", "api", "tts", "打断")
_BUSINESS_HINTS = ("prompt", "sop", "转人工", "话术")
_MULTI_RE = re.compile(r"[,，;；、|/]")
_UNSAFE_PATH_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


@dataclass
class CaseRecord:
    call_id: str
    task_desc: str
    project: str
    result: str
    category_raw: str = ""
    reason1_raw: str = ""
    reason2_raw: str = ""
    note: str = ""
    cats: list[str] = field(default_factory=list)
    business: list[str] = field(default_factory=list)
    infra: list[str] = field(default_factory=list)
    reason2: str = "其他"


def _clean_text(value: Any) -> str:
    raw = "" if value is None else str(value)
    raw = raw.replace("\ufeff", "").replace("\u200b", "")
    raw = re.sub(r"[\r\n]+", " ", raw).strip()
    return "" if raw.lower() == "nan" else raw


def _safe_name(name: str, fallback: str = "default") -> str:
    cleaned = _UNSAFE_PATH_RE.sub("_", (name or "").strip()).strip(". ")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def _to_yymmdd(stamp: str) -> str:
    digits = re.sub(r"\D+", "", stamp or "")
    if len(digits) == 8:
        return digits[2:]
    if len(digits) == 6:
        return digits
    raise ValueError(f"无法识别日期戳：{stamp!r}（期望 YYYYMMDD 或 YYMMDD）")


def _split_multi(value: Any) -> list[str]:
    raw = _clean_text(value)
    if not raw:
        return []
    return [p.strip() for p in _MULTI_RE.split(raw) if p.strip()]


def _canon_category(value: str) -> str:
    key = re.sub(r"\s+", "", _clean_text(value))
    if "业务" in key or "体验" in key:
        return CAT_BUSINESS
    if "基建" in key:
        return CAT_INFRA
    return key or CAT_BUSINESS


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


def _guess_reason_category(reason: str, cats: list[str], index: int) -> str:
    key = re.sub(r"\s+", "", _clean_text(reason)).lower()
    if any(h in key for h in _INFRA_HINTS):
        return CAT_INFRA
    if any(h in key for h in _BUSINESS_HINTS):
        return CAT_BUSINESS
    if len(cats) == 1:
        return cats[0]
    if index < len(cats):
        return cats[index]
    return cats[-1] if cats else CAT_BUSINESS


def _map_result(raw_val: str, bucket_of) -> str:
    cleaned = _clean_text(raw_val)
    if cleaned in (RESULT_PASS, RESULT_FAIL, RESULT_OPT, RESULT_PENDING):
        return cleaned
    bucket = bucket_of(cleaned)
    return {
        "pass": RESULT_PASS,
        "fail": RESULT_FAIL,
        "optimize": RESULT_OPT,
    }.get(bucket, RESULT_PENDING)


def _records_from_file(path: Path, cfg: dict, project_of, bucket_of) -> list[CaseRecord]:
    raw, _ = eng.read_source_file(path, cfg)
    std, _ = eng.standardize(raw, cfg)
    fallback_project = _safe_name(path.stem, "未分类项目")
    out: list[CaseRecord] = []
    for row in std.itertuples(index=False):
        rec = row._asdict()
        call_id = _clean_text(rec.get("call_id"))
        if not call_id:
            continue
        task_desc = _clean_text(rec.get("task_desc"))
        proj, _ = project_of(rec)
        project = _safe_name(proj or fallback_project, fallback_project)
        result = _map_result(_clean_text(rec.get("result")), bucket_of)
        cat_raw = _clean_text(rec.get("category"))
        r1_raw = _clean_text(rec.get("reason1"))
        r2_raw = _clean_text(rec.get("reason2"))
        note = _clean_text(rec.get("note"))

        cats = [_canon_category(c) for c in _split_multi(cat_raw)]
        reasons = _split_multi(r1_raw)
        business: list[str] = []
        infra: list[str] = []
        for idx, reason in enumerate(reasons):
            if _guess_reason_category(reason, cats, idx) == CAT_INFRA:
                infra.append(reason)
            else:
                business.append(reason)
        business, infra = _dedupe(business), _dedupe(infra)
        if CAT_BUSINESS in cats and not business:
            business = _dedupe(reasons) or ["未标注一级原因"]
        if CAT_INFRA in cats and not infra:
            infra = ["其他问题"]
        r2_parts = _split_multi(r2_raw)
        out.append(CaseRecord(
            call_id=call_id,
            task_desc=task_desc,
            project=project,
            result=result,
            category_raw=cat_raw,
            reason1_raw=r1_raw,
            reason2_raw=r2_raw,
            note=note,
            cats=cats,
            business=business,
            infra=infra,
            reason2=r2_parts[0] if r2_parts else "其他",
        ))
    return out


def summarize_records(records: list[CaseRecord]) -> dict:
    """按 (call_id, task_desc) 去重后统计各项计数与原因分布。"""
    deduped: list[CaseRecord] = []
    seen: set[tuple[str, str]] = set()
    for rec in records:
        key = (rec.call_id, rec.task_desc)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(rec)

    counts = Counter(r.result for r in deduped)
    passed = counts[RESULT_PASS]
    failed = counts[RESULT_FAIL]
    optimize = counts[RESULT_OPT]
    pending = counts[RESULT_PENDING]
    qc_volume = passed + failed + optimize

    fails = [r for r in deduped if r.result == RESULT_FAIL]
    biz_fails = [r for r in fails if CAT_BUSINESS in r.cats]
    infra_fails = [r for r in fails if CAT_INFRA in r.cats]

    biz_reasons: dict[str, list[CaseRecord]] = defaultdict(list)
    infra_reasons: dict[str, list[CaseRecord]] = defaultdict(list)
    biz_marks = 0
    infra_marks = 0
    for rec in biz_fails:
        for reason in rec.business:
            biz_reasons[reason].append(rec)
            biz_marks += 1
    for rec in infra_fails:
        for reason in rec.infra:
            infra_reasons[reason].append(rec)
            infra_marks += 1

    return {
        "records": deduped,
        "passed": passed,
        "failed": failed,
        "optimize": optimize,
        "pending": pending,
        "qc_volume": qc_volume,
        "business_fail": len(biz_fails),
        "infra_fail": len(infra_fails),
        "biz_marks": biz_marks,
        "infra_marks": infra_marks,
        "reason_marks": biz_marks + infra_marks,
        "biz_reasons": biz_reasons,
        "infra_reasons": infra_reasons,
    }


def render_summary_txt(project: str, yymmdd: str, stats: dict) -> str:
    """生成可供人工阅读且能被 ``quant.ingest.parse_txt`` 精确对账的纯文本日报。"""
    date_str = f"20{yymmdd[:2]}-{yymmdd[2:4]}-{yymmdd[4:6]}"
    lines = [
        f"{project} 每日case总结（{date_str}）",
        "=" * 48,
        (f"统计说明：质检量{stats['qc_volume']}通 = "
         f"通过{stats['passed']}条 + 不通过{stats['failed']}条 + 待优化{stats['optimize']}条；"
         f"待质检{stats['pending']}条"),
        f"问题分布：业务类问题{stats['business_fail']}条，基建类问题{stats['infra_fail']}条",
        "",
    ]

    def emit_section(title: str, reason_map: dict[str, list[CaseRecord]], marks: int) -> None:
        lines.append(title)
        if not reason_map:
            lines.append("  无")
            lines.append(f"  分节合计 {marks} 项")
            lines.append("")
            return
        for idx, (reason, recs) in enumerate(
            sorted(reason_map.items(), key=lambda kv: (-len(kv[1]), kv[0])), 1
        ):
            r2_counts = Counter(r.reason2 for r in recs)
            r2_desc = "、".join(f"{k}({v})" for k, v in r2_counts.most_common(5))
            lines.append(f"  {idx}. {reason}：{len(recs)}条（二级原因：{r2_desc}）")
            samples = [r.note for r in recs if r.note][:3]
            for sample in samples:
                lines.append(f"     - {sample[:120]}")
        lines.append(f"  分节合计 {marks} 项")
        lines.append("")

    emit_section("一、业务类问题", stats["biz_reasons"], stats["biz_marks"])
    emit_section("二、基建类问题", stats["infra_reasons"], stats["infra_marks"])
    return "\n".join(lines).rstrip() + "\n"


def _write_canonical_csv(path: Path, records: list[CaseRecord]) -> None:
    headers = ["通话ID", "任务说明", "质检结果", "问题类型", "一级原因", "二级原因", "质检备注"]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        for rec in records:
            writer.writerow([
                rec.call_id,
                rec.task_desc,
                rec.result,
                rec.category_raw,
                rec.reason1_raw,
                rec.reason2_raw,
                rec.note,
            ])


def run_case_summary(source: Path, cfg: dict, stamp: str,
                     out_dir: Path | None = None,
                     files: list[Path] | None = None) -> int:
    """扫描源数据并按项目输出 ``每日case总结_*.txt`` 与标准化 CSV。"""
    yymmdd = _to_yymmdd(stamp)
    if files:
        targets = [Path(f) for f in files if Path(f).is_file()]
    elif source.is_file():
        targets = [source]
    elif source.is_dir():
        targets = eng.collect_files(source, cfg)
        if not targets:
            targets = sorted(
                p for p in source.glob("*")
                if p.is_file() and p.suffix.lower() in (".csv", ".xlsx", ".xls")
                and not p.name.startswith("~$")
            )
    else:
        print(f"!! 找不到输入路径：{source}")
        return 2

    if not targets:
        print(f"!! 没有找到可汇总的源文件：{source}")
        return 2

    project_of = eng.build_project_resolver(cfg)
    bucket_of = eng.build_result_mapper(cfg)
    by_project: dict[str, list[CaseRecord]] = defaultdict(list)
    for path in targets:
        try:
            for rec in _records_from_file(path, cfg, project_of, bucket_of):
                by_project[rec.project].append(rec)
        except Exception as exc:
            print(f"!! 跳过 {path.name}：{exc}")

    if not by_project:
        print("!! 没有解析出任何有效通话记录")
        return 2

    cs_cfg = cfg.get("case_summary") or {}
    cfg_root = cs_cfg.get("output_root")
    if out_dir is not None:
        root = Path(out_dir)
    elif cfg_root:
        root = Path(str(cfg_root))
    else:
        base = Path(cfg.get("_config_path") or ".").resolve().parent
        raw_out = Path(str((cfg.get("paths") or {}).get("output_dir", "输出")))
        root = raw_out if raw_out.is_absolute() else (base / raw_out)

    day_raw_root = root / yymmdd / "每日case总结" / "原始数据"
    written = 0
    for project, recs in sorted(by_project.items()):
        safe_proj = _safe_name(project)
        proj_dir = day_raw_root / safe_proj
        proj_dir.mkdir(parents=True, exist_ok=True)
        stats = summarize_records(recs)
        csv_path = proj_dir / f"{safe_proj}_{yymmdd}.csv"
        txt_path = proj_dir / f"每日case总结_{safe_proj}_{yymmdd}.txt"
        _write_canonical_csv(csv_path, stats["records"])
        txt_path.write_text(render_summary_txt(safe_proj, yymmdd, stats), encoding="utf-8")
        print(f"  [OK] {safe_proj}: 质检量 {stats['qc_volume']} "
              f"(通过 {stats['passed']} / 不通过 {stats['failed']} / 待优化 {stats['optimize']}) → {txt_path}")
        written += 1

    print(f"\n每日 case 总结已输出 {written} 个项目 → {day_raw_root}")
    return 0
