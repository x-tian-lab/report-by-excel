# -*- coding: utf-8 -*-
"""摄取：把上游每天产出的 ``原始数据/`` 折成事实表，并与日报 txt 对账。

为什么以 CSV 为源、而不是解析 txt：
* txt 是给人看的，只保留了「不通过」的聚合，没有语言/版本维度、没有待优化明细；
* CSV 是上游自己写进 ``原始数据/`` 的全量导出，是「同一份数据的地面真相」。

txt 的作用是**对账**：本层重算出来的每一个数字，都要和当天发出去的日报逐项相等。
不相等就落一条 ``recon.ok=0``，报告里直接红出来 —— 口径漂移必须让人看见。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import parsing as P
from . import store

SUBDIR = "每日case总结"
RAW_SUBDIR = "原始数据"

# 日报 txt 里的数字（多块合并且不重复计：统计说明里的「质检量」优先）
RE_BREAKDOWN = re.compile(
    r"质检量(\d+)通\s*=\s*通过(\d+)条\s*\+\s*不通过(\d+)条\s*\+\s*待优化(\d+)条"
)
RE_VOLUME = re.compile(r"质检量(\d+)通")
RE_BUSINESS = re.compile(r"业务类问题(\d+)条")
RE_INFRA = re.compile(r"基建类问题(\d+)条")
RE_PENDING = re.compile(r"待质检(\d+)条")
RE_MARKS = re.compile(r"分节合计\s*(\d+)\s*项")


@dataclass
class IngestResult:
    ok: bool = True
    days: int = 0
    projects: int = 0
    recon_bad: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    run_id: str = ""


# ---------------------------------------------------------------- 路径
def default_root(repo_root: Path) -> Path:
    """数据根目录，按优先级取：环境变量 → config.yaml → 仓库内 ``输出/``。

    不写死某个人的桌面路径：换台机器、换个账号就跑不起来，而报错信息又会指向
    一个「看起来像是配置问题」的地方，排查成本比直接报错高得多。
    """
    env = os.environ.get("QUANT_DATA_ROOT")
    if env:
        return Path(env)
    cfg = repo_root / "config.yaml"
    if cfg.exists():
        text = cfg.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"output_root:\s*[\"']([^\"']+)[\"']", text)
        if m:
            return Path(m.group(1))
    return repo_root / "输出"


def stamp_to_date(stamp: str) -> str:
    """261105 → 2026-11-05。"""
    return f"20{stamp[0:2]}-{stamp[2:4]}-{stamp[4:6]}"


def project_meta(project: str) -> dict:
    side = "呼入" if "呼入" in project else "外呼"
    scene = ""
    for key in ("妥投", "重派"):
        if key in project:
            scene = key
            break
    return {"side": side, "scene": scene}


def find_txt(project_dir: Path) -> Path | None:
    files = sorted(p for p in project_dir.glob("每日case总结_*.txt") if p.is_file())
    return files[0] if files else None


# ---------------------------------------------------------------- 对账
def parse_txt(path: Path) -> dict:
    """从日报 txt 抽出可比对的数字。多次出现（多通话日期分块）按块求和。"""
    text = path.read_text(encoding="utf-8", errors="replace")
    out: dict[str, float] = {}
    breakdown = RE_BREAKDOWN.findall(text)
    if breakdown:
        vol = passed = failed = opt = 0
        for v, p, f, o in breakdown:
            vol += int(v)
            passed += int(p)
            failed += int(f)
            opt += int(o)
        out.update(qc_volume=vol, passed=passed, failed=failed, optimize=opt)
    else:
        vols = [int(x) for x in RE_VOLUME.findall(text)]
        if vols:
            out["qc_volume"] = sum(vols)
    for key, regex in (("business_fail", RE_BUSINESS), ("infra_fail", RE_INFRA),
                       ("pending", RE_PENDING), ("reason_marks", RE_MARKS)):
        hits = [int(x) for x in regex.findall(text)]
        if hits:
            out[key] = sum(hits)
    return out


def reconcile(date: str, stamp: str, project: str, bundle_counts: dict,
              txt: Path | None) -> list[dict]:
    rows: list[dict] = []
    if txt is None:
        rows.append({"date": date, "project": project, "metric": "txt_present",
                     "expect": 1.0, "actual": 0.0, "ok": 0,
                     "note": "没有找到每日 case 总结 txt，无法对账"})
        return rows
    expect = parse_txt(txt)
    if not expect:
        rows.append({"date": date, "project": project, "metric": "txt_parsed",
                     "expect": 1.0, "actual": 0.0, "ok": 0,
                     "note": f"txt 里没解析出任何数字：{txt.name}"})
        return rows
    for metric, exp in sorted(expect.items()):
        act = bundle_counts.get(metric)
        if act is None:
            continue
        ok = int(float(act) == float(exp))
        rows.append({"date": date, "project": project, "metric": metric,
                     "expect": float(exp), "actual": float(act), "ok": ok,
                     "note": "" if ok else "中间层重算值与日报不一致（口径漂移或上游改版）"})
    return rows


# ---------------------------------------------------------------- 汇总
def aggregate(records: list[P.CallRecord]) -> dict:
    """把通话记录折成指标。所有计数口径见 parsing 模块文档。"""
    counts = {r: 0 for r in P.RESULTS}
    for rec in records:
        counts[rec.result] += 1

    fails = [r for r in records if r.is_fail]
    business = [r for r in fails if r.has_cat(P.CAT_BUSINESS)]
    infra = [r for r in fails if r.has_cat(P.CAT_INFRA)]

    marks = 0
    reason_map: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    reason2_map: dict[tuple[str, str, str], int] = defaultdict(int)
    for cat, subset in ((P.CAT_BUSINESS, business), (P.CAT_INFRA, infra)):
        for rec in subset:
            picks = rec.reasons_of(cat)
            marks += len(picks)
            for reason in picks:
                cell = reason_map[(cat, reason)]
                cell[0] += 1
                cell[1] += 1
                reason2_map[(cat, reason, rec.reason2)] += 1

    family: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0, 0, 0])
    for rec in records:
        cell = family[(rec.language, rec.version)]
        cell[0] += 1 if rec.result in (P.RESULT_PASS, P.RESULT_FAIL, P.RESULT_OPT) else 0
        cell[1] += 1 if rec.result == P.RESULT_PASS else 0
        cell[2] += 1 if rec.result == P.RESULT_FAIL else 0
        cell[3] += 1 if rec.result == P.RESULT_OPT else 0
        cell[4] += 1 if rec.result == P.RESULT_PENDING else 0

    return {
        "records": len(records),
        "passed": counts[P.RESULT_PASS],
        "failed": counts[P.RESULT_FAIL],
        "optimize": counts[P.RESULT_OPT],
        "pending": counts[P.RESULT_PENDING],
        "qc_volume": counts[P.RESULT_PASS] + counts[P.RESULT_FAIL] + counts[P.RESULT_OPT],
        "business_fail": len(business),
        "infra_fail": len(infra),
        "reason_marks": marks,
        "reason": reason_map,
        "reason2": reason2_map,
        "family": family,
    }


def build_day_bundle(root: Path, stamp: str) -> dict:
    """读一天的所有项目，产出可直接入库的 bundle。"""
    date = stamp_to_date(stamp)
    raw_root = root / stamp / SUBDIR / RAW_SUBDIR
    bundle = {
        "day_project": [], "family": [], "reason": [], "reason2": [],
        "recon": [], "projects": [],
        "skipped": [],
    }
    if not raw_root.is_dir():
        bundle["skipped"].append(f"{stamp}: 没有 {RAW_SUBDIR} 目录")
        return bundle

    project_dirs = sorted(p for p in raw_root.iterdir() if p.is_dir())
    for pdir in project_dirs:
        project = pdir.name
        records, stats = P.load_project_dir(pdir, project)
        bundle["skipped"].extend(stats["skipped"])
        if not records:
            continue

        agg = aggregate(records)
        fingerprint = _fingerprint(sorted(pdir.glob("*.csv")))
        now = datetime.now().isoformat(timespec="seconds")

        bundle["day_project"].append({
            "date": date, "stamp": stamp, "project": project,
            "files": stats["files"], "raw_rows": stats["raw_rows"],
            "records": agg["records"], "qc_volume": agg["qc_volume"],
            "passed": agg["passed"], "failed": agg["failed"],
            "optimize": agg["optimize"], "pending": agg["pending"],
            "business_fail": agg["business_fail"], "infra_fail": agg["infra_fail"],
            "reason_marks": agg["reason_marks"], "fingerprint": fingerprint,
            "project_dir": str(pdir), "ingested_at": now,
        })

        for (lang, ver), cell in sorted(agg["family"].items()):
            bundle["family"].append({
                "date": date, "project": project, "language": lang, "version": ver,
                "qc_volume": cell[0], "passed": cell[1], "failed": cell[2],
                "optimize": cell[3], "pending": cell[4],
            })

        for (cat, reason), cell in agg["reason"].items():
            bundle["reason"].append({
                "date": date, "project": project, "category": cat, "reason1": reason,
                "calls": cell[0], "marks": cell[1],
            })

        for (cat, reason, r2), calls in agg["reason2"].items():
            bundle["reason2"].append({
                "date": date, "project": project, "category": cat,
                "reason1": reason, "reason2": r2, "calls": calls,
            })

        meta = project_meta(project)
        bundle["projects"].append({"project": project, "date": date, **meta})
        bundle["recon"].extend(reconcile(date, stamp, project, agg, find_txt(pdir)))

    return bundle


def _fingerprint(files: list[Path]) -> str:
    """源文件内容指纹：文件变了，指标就该变；指纹相同说明是重复跑。"""
    h = hashlib.sha256()
    for path in files:
        try:
            h.update(path.name.encode("utf-8"))
            h.update(path.read_bytes())
        except OSError:
            continue
    return h.hexdigest()[:16]


# ---------------------------------------------------------------- 入口
def run_ingest(root: Path, db_path: Path, only: list[str] | None = None,
               rebuild: bool = False) -> IngestResult:
    started = datetime.now()
    run_id = f"ingest-{started:%Y%m%d-%H%M%S}"
    if rebuild:
        for sidecar in (
            db_path,
            db_path.with_name(db_path.name + "-wal"),
            db_path.with_name(db_path.name + "-shm"),
        ):
            if sidecar.exists():
                sidecar.unlink()
    with contextlib.closing(store.connect(db_path)) as conn:
        stamps = only or sorted(
            p.name for p in root.iterdir()
            if p.is_dir() and re.fullmatch(r"\d{6}", p.name)
        )
        result = IngestResult(run_id=run_id)
        total_projects = 0
        for stamp in stamps:
            try:
                bundle = build_day_bundle(root, stamp)
            except Exception as exc:  # 单个日期坏掉不该拖垮整批
                result.skipped.append(f"{stamp}: 摄取失败 {exc}")
                continue
            result.skipped.extend(bundle["skipped"])
            if not bundle["day_project"]:
                continue
            store.replace_day(conn, stamp_to_date(stamp), bundle)
            result.days += 1
            total_projects += len(bundle["day_project"])
            bad = [r for r in bundle["recon"] if not r["ok"]]
            for row in bad:
                result.recon_bad.append(
                    f"{stamp}/{row['project']}/{row['metric']}: 日报={row['expect']} 重算={row['actual']}"
                )

        result.projects = total_projects
        result.ok = not result.recon_bad
        store.log_run(conn, run_id, started.isoformat(timespec="seconds"), result.days,
                      total_projects, result.ok, "; ".join(result.skipped[:20]))
        return result
