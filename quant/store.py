# -*- coding: utf-8 -*-
"""指标库读写（SQLite）。

写入策略：**以「日 × 项目」为单位整体替换**（先删后插），所以重跑同一天是幂等的。
不采用「有则跳过」的做法 —— 上游补数、重跑 ``--replay`` 之后，中间层必须跟着变。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from . import schema

DB_NAME = "quant.db"


def connect(db_path: Path, create: bool = True) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    if create:
        schema.init_db(conn)
    return conn


def open_db(db_path: Path) -> sqlite3.Connection:
    """只读场景：库不存在就报错，避免静默建空库让人以为「有数据」。"""
    if not db_path.exists():
        raise FileNotFoundError(f"指标库不存在：{db_path}（先跑 `python -m quant ingest`）")
    return connect(db_path, create=False)


# ------------------------------------------------------------------ 写入
def replace_day(conn: sqlite3.Connection, date: str, bundle: dict) -> None:
    """替换某一天的全部事实。``bundle`` 结构见 :func:`quant.ingest.build_day_bundle`。"""
    conn.execute("DELETE FROM fact_day_project WHERE date=?", (date,))
    conn.execute("DELETE FROM fact_family WHERE date=?", (date,))
    conn.execute("DELETE FROM fact_reason WHERE date=?", (date,))
    conn.execute("DELETE FROM fact_reason2 WHERE date=?", (date,))
    conn.execute("DELETE FROM recon WHERE date=?", (date,))

    conn.executemany(
        """INSERT INTO fact_day_project(date, stamp, project, files, raw_rows, records,
              qc_volume, passed, failed, optimize, pending, business_fail, infra_fail,
              reason_marks, fingerprint, project_dir, ingested_at)
           VALUES(:date,:stamp,:project,:files,:raw_rows,:records,:qc_volume,:passed,
              :failed,:optimize,:pending,:business_fail,:infra_fail,:reason_marks,
              :fingerprint,:project_dir,:ingested_at)""",
        bundle["day_project"],
    )
    conn.executemany(
        """INSERT OR REPLACE INTO fact_family(date, project, language, version,
              qc_volume, passed, failed, optimize, pending)
           VALUES(:date,:project,:language,:version,:qc_volume,:passed,:failed,
              :optimize,:pending)""",
        bundle["family"],
    )
    conn.executemany(
        """INSERT OR REPLACE INTO fact_reason(date, project, category, reason1, calls, marks)
           VALUES(:date,:project,:category,:reason1,:calls,:marks)""",
        bundle["reason"],
    )
    conn.executemany(
        """INSERT OR REPLACE INTO fact_reason2(date, project, category, reason1, reason2, calls)
           VALUES(:date,:project,:category,:reason1,:reason2,:calls)""",
        bundle["reason2"],
    )
    conn.executemany(
        """INSERT OR REPLACE INTO recon(date, project, metric, expect, actual, ok, note)
           VALUES(:date,:project,:metric,:expect,:actual,:ok,:note)""",
        bundle["recon"],
    )
    for proj in bundle["projects"]:
        conn.execute(
            """INSERT INTO dim_project(project, side, scene, first_seen, last_seen)
               VALUES(:project,:side,:scene,:date,:date)
               ON CONFLICT(project) DO UPDATE SET
                 side=excluded.side, scene=excluded.scene,
                 first_seen=MIN(dim_project.first_seen, excluded.first_seen),
                 last_seen=MAX(dim_project.last_seen, excluded.last_seen)""",
            proj,
        )
    conn.commit()


def log_run(conn: sqlite3.Connection, run_id: str, started: str, dates: int,
            projects: int, ok: bool, detail: str) -> None:
    conn.execute(
        """INSERT OR REPLACE INTO run_log(run_id, started_at, finished_at, dates,
              projects, ok, detail) VALUES(?,?,?,?,?,?,?)""",
        (run_id, started, datetime.now().isoformat(timespec="seconds"),
         dates, projects, 1 if ok else 0, detail),
    )
    conn.commit()


# ------------------------------------------------------------------ 查询
def dates(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT DISTINCT date FROM fact_day_project ORDER BY date").fetchall()
    return [r["date"] for r in rows]


def latest_date(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT MAX(date) AS d FROM fact_day_project").fetchone()
    return row["d"] if row and row["d"] else None


def day_rows(conn: sqlite3.Connection, date: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM fact_day_project WHERE date=? ORDER BY project", (date,)
    ).fetchall()


def series(conn: sqlite3.Connection, project: str | None, since: str,
           until: str | None = None) -> list[sqlite3.Row]:
    """按日聚合的项目序列；project=None 时是全部项目的合计。"""
    hi = until or "9999-99-99"
    if project:
        return conn.execute(
            """SELECT * FROM fact_day_project
               WHERE project=? AND date>=? AND date<=? ORDER BY date""",
            (project, since, hi),
        ).fetchall()
    return conn.execute(
        """SELECT date,
                  SUM(files) files, SUM(raw_rows) raw_rows, SUM(records) records,
                  SUM(qc_volume) qc_volume, SUM(passed) passed, SUM(failed) failed,
                  SUM(optimize) optimize, SUM(pending) pending,
                  SUM(business_fail) business_fail, SUM(infra_fail) infra_fail,
                  SUM(reason_marks) reason_marks
           FROM fact_day_project WHERE date>=? AND date<=?
           GROUP BY date ORDER BY date""",
        (since, hi),
    ).fetchall()


def reasons(conn: sqlite3.Connection, date: str, project: str | None = None) -> list[sqlite3.Row]:
    if project:
        return conn.execute(
            """SELECT * FROM fact_reason WHERE date=? AND project=?
               ORDER BY marks DESC, calls DESC""",
            (date, project),
        ).fetchall()
    return conn.execute(
        """SELECT category, reason1, SUM(calls) calls, SUM(marks) marks
           FROM fact_reason WHERE date=? GROUP BY category, reason1
           ORDER BY marks DESC, calls DESC""",
        (date,),
    ).fetchall()


def reason_series(conn: sqlite3.Connection, since: str, until: str,
                  project: str | None = None) -> list[sqlite3.Row]:
    if project:
        return conn.execute(
            """SELECT date, category, reason1, SUM(calls) calls, SUM(marks) marks
               FROM fact_reason WHERE date BETWEEN ? AND ? AND project=?
               GROUP BY date, category, reason1""",
            (since, until, project),
        ).fetchall()
    return conn.execute(
        """SELECT date, category, reason1, SUM(calls) calls, SUM(marks) marks
           FROM fact_reason WHERE date BETWEEN ? AND ?
           GROUP BY date, category, reason1""",
        (since, until),
    ).fetchall()


def families(conn: sqlite3.Connection, date: str, project: str | None = None) -> list[sqlite3.Row]:
    if project:
        return conn.execute(
            """SELECT * FROM fact_family WHERE date=? AND project=?
               ORDER BY qc_volume DESC""",
            (date, project),
        ).fetchall()
    return conn.execute(
        """SELECT language, version, SUM(qc_volume) qc_volume, SUM(passed) passed,
                  SUM(failed) failed, SUM(optimize) optimize, SUM(pending) pending
           FROM fact_family WHERE date=? GROUP BY language, version
           ORDER BY qc_volume DESC""",
        (date,),
    ).fetchall()


def recon_failures(conn: sqlite3.Connection, date: str | None = None) -> list[sqlite3.Row]:
    sql = "SELECT * FROM recon WHERE ok=0"
    args: tuple = ()
    if date:
        sql += " AND date=?"
        args = (date,)
    return conn.execute(sql + " ORDER BY date DESC, project", args).fetchall()


def recon_summary(conn: sqlite3.Connection) -> dict:
    row = conn.execute(
        """SELECT COUNT(*) total, SUM(ok) ok FROM recon"""
    ).fetchone()
    total = row["total"] or 0
    ok = row["ok"] or 0
    return {"total": total, "ok": ok, "bad": total - ok}
