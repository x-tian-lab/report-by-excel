# -*- coding: utf-8 -*-
"""质量闸门：借 Great Expectations / Soda 的「具名校验 + severity」。

抄的是**分级**，不是那套 DSL。规则只有一条：``error`` 阻断结论，``warn`` 只提示。

阻断的意义在于：对账不一致、计数不守恒这类问题一旦出现，后面所有比率都是错的，
这时候「今天错误率 8.57%」这种话不该出现在报告里 —— 报告要显示「结论不可用」，
而不是把错误数字加粗。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import calendar as cal
from . import measures as M

MAX_PENDING_RATIO = 0.30
MIN_SAMPLE = 20
MAX_UNLABELED_RATIO = 0.30


@dataclass
class Check:
    name: str
    severity: str            # error | warn
    passed: bool
    message: str = ""
    details: list[str] = field(default_factory=list)

    @property
    def blocking(self) -> bool:
        return self.severity == "error" and not self.passed


def _ok(name: str, severity: str, message: str = "") -> Check:
    return Check(name, severity, True, message)


def _bad(name: str, severity: str, message: str, details: list[str] | None = None) -> Check:
    return Check(name, severity, False, message, details or [])


def run(conn, date: str, lookback: int = 14) -> list[Check]:
    checks: list[Check] = []
    rows = conn.execute(
        "SELECT * FROM fact_day_project WHERE date=? ORDER BY project", (date,)
    ).fetchall()
    if not rows:
        return [_bad("fact.has_rows", "error", f"{date} 没有任何项目数据")]

    # ---- 错误级：数字本身不可信 -------------------------------------------
    recon_total = conn.execute(
        "SELECT COUNT(*) c FROM recon WHERE date=?", (date,)
    ).fetchone()["c"]
    bad_recon = conn.execute(
        "SELECT * FROM recon WHERE date=? AND ok=0", (date,)
    ).fetchall()
    if bad_recon:
        checks.append(_bad(
            "recon.matches_daily_report", "error",
            f"{len(bad_recon)} 项与日报对账不一致，本日比率不可用",
            [f"{r['project']}/{r['metric']}: 日报={r['expect']} 重算={r['actual']}"
             for r in bad_recon[:8]],
        ))
    elif recon_total == 0:
        checks.append(_bad(
            "recon.matches_daily_report", "warn",
            "当日没有对账记录（未与上游日报比对）",
        ))
    else:
        checks.append(_ok("recon.matches_daily_report", "error", "与日报逐项一致"))

    broken_sum = [r["project"] for r in rows
                  if r["passed"] + r["failed"] + r["optimize"] != r["qc_volume"]]
    checks.append(
        _bad("fact.status_sum", "error", "状态之和 != 质检量", broken_sum)
        if broken_sum else _ok("fact.status_sum", "error", "通过+不通过+待优化 = 质检量")
    )

    crowded = [f"{r['project']}: records={r['records']} > raw_rows={r['raw_rows']}"
               for r in rows if r["raw_rows"] and r["records"] > r["raw_rows"]]
    checks.append(
        _bad("fact.records_within_rows", "error", "去重后条数超过原始行数（说明读错列或重复计数）", crowded)
        if crowded else _ok("fact.records_within_rows", "error", "去重后条数 ≤ 原始行数")
    )

    # ---- 提示级：数字可信，但结论要打折 -----------------------------------
    gap_note = cal.recent_gap_note(conn, date, lookback)
    checks.append(
        _bad("calendar.weekday_coverage", "warn", gap_note or "") if gap_note
        else _ok("calendar.weekday_coverage", "warn", "近两周无明显缺口")
    )

    thin = [f"{r['project']}({r['qc_volume']}通)" for r in rows if r["qc_volume"] < MIN_SAMPLE]
    checks.append(
        _bad("sample.size", "warn",
             f"质检量 < {MIN_SAMPLE} 通，比率置信区间会很宽，不宜横向比较", thin)
        if thin else _ok("sample.size", "warn", "各项目样本量够")
    )

    heavy = [f"{r['project']} {r['pending']}条({M.rate(r['pending'], r['pending'] + r['qc_volume']) * 100:.0f}%)"
             for r in rows
             if M.rate(r["pending"], r["pending"] + r["qc_volume"]) >= MAX_PENDING_RATIO]
    checks.append(
        _bad("pending.ratio", "warn", f"待质检占比 ≥ {MAX_PENDING_RATIO:.0%}，疑似导出不全", heavy)
        if heavy else _ok("pending.ratio", "warn", "待质检占比正常")
    )

    unlabeled = conn.execute(
        """SELECT project, SUM(calls) c FROM fact_reason
           WHERE date=? AND reason1 IN ('未标注一级原因','其他问题')
           GROUP BY project""", (date,)
    ).fetchall()
    total_fail = max(sum(r["failed"] for r in rows), 1)
    slack = sum(r["c"] for r in unlabeled)
    if M.rate(slack, total_fail) >= MAX_UNLABELED_RATIO:
        checks.append(_bad(
            "reason.labeled", "warn",
            f"「未标注/其他」占不通过的 {M.rate(slack, total_fail) * 100:.0f}%，归因不可靠",
            [f"{r['project']} {r['c']}条" for r in unlabeled],
        ))
    else:
        checks.append(_ok("reason.labeled", "warn", "原因标注率正常"))
    return checks


def summary(checks: list[Check]) -> dict:
    errors = [c for c in checks if c.severity == "error" and not c.passed]
    warns = [c for c in checks if c.severity == "warn" and not c.passed]
    return {
        "total": len(checks),
        "errors": len(errors),
        "warns": len(warns),
        "blocked": bool(errors),
        "failed_errors": [c.message for c in errors],
    }
