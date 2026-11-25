# -*- coding: utf-8 -*-
"""显式日历 —— 借自 qlib 的 ``calendars/day.txt``。

qlib 把行情按**交易日历**索引，而不是「文件里出现过的日期」。差别在于：
缺席的一天是「那天没开市」还是「数据没采到」，日历必须能区分，否则缺口会被悄悄跳过。

本层同理。上游的目录名就是一份隐式日历，但缺少两天时，现在的做法是按「有数日」回退基线 ——
统计上没错，可**没人知道 11-12 到底该不该有数据**。所以：

* 工作日没有导出 → ``missing_weekday``，这是异常，进质量闸门；
* 周末没有导出 → ``weekend_gap``，正常，不报警；
* 有导出 → ``exported``，累计当日质检量。

另外提供「上周同日」定位：错峰对比比「上一个有数日」更公平（周一和周五的班次结构不同）。
"""

from __future__ import annotations

import re
from datetime import date as _date, timedelta
from pathlib import Path


def stamp_to_date(stamp: str) -> str:
    return f"20{stamp[0:2]}-{stamp[2:4]}-{stamp[4:6]}"


def date_to_stamp(d: str) -> str:
    return d[2:4] + d[5:7] + d[8:10]


def build(conn, root: Path, stamps: list[str] | None = None) -> dict:
    """扫描目录范围，重建 ``dim_calendar``。幂等。

    范围取「目录里最早 stamp」到「最晚 stamp」，中间每一天都登记，
    包括 23 点那种「目录建了但没导出」的日子。
    """
    stamps = stamps or sorted(
        p.name for p in root.iterdir()
        if p.is_dir() and re.fullmatch(r"\d{6}", p.name)
    )
    if not stamps:
        return {"days": 0, "exported": 0, "missing_weekday": 0, "weekend_gap": 0}

    known = {stamp_to_date(s): s for s in stamps}
    start, end = min(known), max(known)
    d0 = _date.fromisoformat(start)
    d1 = _date.fromisoformat(end)

    volumes: dict[str, int] = {}
    for row in conn.execute("SELECT date, SUM(qc_volume) v FROM fact_day_project GROUP BY date"):
        volumes[row["date"]] = row["v"] or 0

    rows = []
    d = d0
    while d <= d1:
        key = d.isoformat()
        weekend = 1 if d.weekday() >= 5 else 0
        vol = volumes.get(key, 0)
        if key in known and vol > 0:
            status = "exported"
        elif weekend:
            status = "weekend_gap"
        else:
            status = "missing_weekday"
        rows.append((key, known.get(key, ""), d.weekday(), weekend,
                     1 if status == "exported" else 0, vol, status))
        d += timedelta(days=1)

    conn.execute("DELETE FROM dim_calendar")
    conn.executemany(
        """INSERT INTO dim_calendar(date, stamp, weekday, is_weekend, has_data, qc_volume, status)
           VALUES(?,?,?,?,?,?,?)""",
        rows,
    )
    conn.commit()
    tally = {s: sum(1 for r in rows if r[6] == s)
             for s in ("exported", "missing_weekday", "weekend_gap")}
    return {"days": len(rows), **tally}


def gaps(conn, date_from: str | None = None, date_to: str | None = None,
         only_weekday: bool = True) -> list[dict]:
    """列出缺口。默认只列工作日的（周末没数是正常的）。"""
    sql = "SELECT * FROM dim_calendar WHERE 1=1"
    args: list = []
    if date_from:
        sql += " AND date>=?"
        args.append(date_from)
    if date_to:
        sql += " AND date<=?"
        args.append(date_to)
    if only_weekday:
        sql += " AND status='missing_weekday'"
    sql += " ORDER BY date"
    return [dict(r) for r in conn.execute(sql, args)]


def calendar_days(conn, date_from: str, date_to: str) -> list[str]:
    return [r["date"] for r in conn.execute(
        "SELECT date FROM dim_calendar WHERE date BETWEEN ? AND ? ORDER BY date",
        (date_from, date_to),
    )]


def same_weekday(conn, date: str, weeks_back: int = 1) -> str | None:
    """上周同日（有数才算）。错峰对比用。"""
    target = _date.fromisoformat(date) - timedelta(weeks=weeks_back)
    row = conn.execute(
        "SELECT date FROM dim_calendar WHERE date=? AND has_data=1", (target.isoformat(),)
    ).fetchone()
    return row["date"] if row else None


def recent_gap_note(conn, date: str, lookback: int = 14) -> str | None:
    """近 N 个日历日内的工作日缺口，一句话说清。"""
    start = (_date.fromisoformat(date) - timedelta(days=lookback)).isoformat()
    missed = gaps(conn, start, date)
    if not missed:
        return None
    names = "、".join(f"{m['date'][5:]}({'一二三四五六日'[m['weekday']]})" for m in missed[:6])
    more = f" 等 {len(missed)} 天" if len(missed) > 6 else ""
    return f"工作日无导出：{names}{more} —— 趋势线在这些点上是有断点的"
