# -*- coding: utf-8 -*-
"""前视偏差自检 —— 借自 freqtrade 的 ``lookahead-analysis``。

freqtrade 没法从代码里看出「有没有偷看未来」，于是它**换一种跑法再比结果**：
把数据切成只剩到某根 K 线，重跑一遍，如果指标值/信号变了，说明有前视偏差。

监控报表里最容易犯的同类错误是：给 11-05 出简报，趋势图却画到了 11-24。
这种 bug 不会报错，只会让你用「后来才知道的事」解释「当时的判断」。本模块就是那道闸门：

    用「截断到 T 的库」和「全库 + as_of=T」分别算一遍，逐项比对，不一致就是有前视。

跑法：``python -m quant verify [--date YYYYMMDD]``
"""

from __future__ import annotations

import sqlite3

from . import analyze, metrics as metrics_mod, schema, store

TOL = 1e-9
DATE_TABLES = ("fact_day_project", "fact_family", "fact_reason", "fact_reason2", "recon")


def clone_until(conn: sqlite3.Connection, date: str) -> sqlite3.Connection:
    """把 ``date``（含）之前的数据复制到一个内存库。"""
    mem = sqlite3.connect(":memory:")
    mem.row_factory = sqlite3.Row
    schema.init_db(mem)

    for table in DATE_TABLES:
        rows = conn.execute(f"SELECT * FROM {table} WHERE date<=?", (date,)).fetchall()
        if not rows:
            continue
        cols = list(rows[0].keys())
        placeholders = ",".join("?" * len(cols))
        mem.executemany(
            f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES({placeholders})",
            [tuple(r) for r in rows],
        )

    dims = conn.execute("SELECT * FROM dim_project").fetchall()
    if dims:
        cols = list(dims[0].keys())
        mem.executemany(
            f"INSERT OR REPLACE INTO dim_project({','.join(cols)}) "
            f"VALUES({','.join('?' * len(cols))})",
            [tuple(r) for r in dims],
        )

    cal = conn.execute("SELECT * FROM dim_calendar WHERE date<=?", (date,)).fetchall()
    if cal:
        cols = list(cal[0].keys())
        mem.executemany(
            f"INSERT OR REPLACE INTO dim_calendar({','.join(cols)}) "
            f"VALUES({','.join('?' * len(cols))})",
            [tuple(r) for r in cal],
        )
    mem.commit()
    return mem


def _fingerprint(conn, date: str, days: int, reg) -> dict:
    """一次「完整分析」的可比指纹：简报 + 趋势 + 派生指标。"""
    brief = analyze.build_brief(conn, date, window=7)
    fp: dict = {
        "global.qc_volume": brief.qc_volume,
        "global.failed": brief.failed,
        "global.fail_rate": brief.fail_rate,
        "global.base_rate": brief.base_rate,
        "global.verdict": brief.verdict,
        "global.ci_lo": brief.ci[0],
        "global.ci_hi": brief.ci[1],
    }
    for p in brief.projects:
        fp[f"proj.{p.project}.rate"] = p.fail_rate
        fp[f"proj.{p.project}.base"] = p.base_rate
        fp[f"proj.{p.project}.verdict"] = p.verdict
        fp[f"proj.{p.project}.z"] = p.z if p.z is not None else 0.0
        for s in p.reasons:
            fp[f"reason.{p.project}.{s.reason1}"] = s.share
        if p.attrib is not None:
            # 归因也纳入指纹：它的基线一旦多算一天，贡献值就会悄悄变
            fp[f"attrib.{p.project}.verdict"] = p.attrib.verdict
            fp[f"attrib.{p.project}.delta"] = p.attrib.delta_pp
            fp[f"attrib.{p.project}.explained"] = p.attrib.explained_pp
            for i in p.attrib.items:
                fp[f"attrib.{p.project}.{i.key}"] = i.contrib_pp

    for row in analyze.trend(conn, None, days=days, until=date):
        fp[f"trend.{row['date']}"] = row["fail_rate"]

    if reg:
        dates = [d for d in store.dates(conn) if d <= date][-30:]
        for p in brief.projects:
            for mid, val in metrics_mod.snapshot(conn, p.project, dates, reg).items():
                fp[f"metric.{p.project}.{mid}"] = val if val is not None else 0.0
    return fp


def verify(conn, date: str, days: int = 14, reg=None) -> dict:
    """全库 vs 截断库，逐项比对。返回差异列表。"""
    full = _fingerprint(conn, date, days, reg)
    mem = clone_until(conn, date)
    try:
        sliced = _fingerprint(mem, date, days, reg)
    finally:
        mem.close()

    diffs = []
    for key in sorted(set(full) | set(sliced)):
        a, b = full.get(key), sliced.get(key)
        if isinstance(a, str) or isinstance(b, str):
            if a != b:
                diffs.append({"key": key, "full": a, "sliced": b})
            continue
        av, bv = a if a is not None else 0.0, b if b is not None else 0.0
        if abs(float(av) - float(bv)) > TOL:
            diffs.append({"key": key, "full": av, "sliced": bv})

    return {
        "date": date,
        "ok": not diffs,
        "checked": len(full),
        "diffs": diffs,
    }
