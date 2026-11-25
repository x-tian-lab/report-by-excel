# -*- coding: utf-8 -*-
"""SQLite 表结构。

三层：
1. **维度** ``dim_project`` —— 项目是唯一稳定的分析对象；
2. **事实** ``fact_day_project`` / ``fact_family`` / ``fact_reason`` / ``fact_reason2``
   —— 全部是「粒度明确的计数」，不做比率，比率在查询时按度量定义算；
3. **审计** ``recon`` —— 与上游日报对账的结果；``run_log`` —— 每次 ingest 的批次记录。

为什么比率不落库：分母一变（口径调整、补数）比率就作废。存计数，比率永远现算，
这也是 dbt / MetricFlow 的一贯做法。

第二组表（``dim_symbol`` / ``fact_bar`` / ``fact_market_check``）是**行情侧**，
来自另一个数据源，但复用同一套「维度 + 事实 + 审计」骨架，也放在同一个库里。
"""

from __future__ import annotations

SCHEMA_VERSION = "2"

DDL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

-- 维度：项目 -------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dim_project (
    project    TEXT PRIMARY KEY,   -- 项目A / 项目B_场景1 / 项目B_场景2（上游目录里的项目名）
    side       TEXT,               -- 进线 / 外呼（可留空，纯展示用）
    scene      TEXT,               -- 场景细分 / ''（无细分）
    first_seen TEXT,
    last_seen  TEXT
);

-- 维度：日历（借 qlib 的 calendar：日期轴必须显式，缺口不能靠「有数日」隐式跳过）
CREATE TABLE IF NOT EXISTS dim_calendar (
    date     TEXT PRIMARY KEY,
    stamp    TEXT,
    weekday  INTEGER,              -- 0=周一
    is_weekend INTEGER NOT NULL DEFAULT 0,
    has_data   INTEGER NOT NULL DEFAULT 0,
    qc_volume  INTEGER NOT NULL DEFAULT 0,
    status     TEXT                -- exported / weekend_gap / missing_weekday
);

-- 事实 1：日 × 项目 ------------------------------------------------------
CREATE TABLE IF NOT EXISTS fact_day_project (
    date          TEXT NOT NULL,   -- 2026-11-05
    stamp         TEXT NOT NULL,   -- 261105（上游目录名）
    project       TEXT NOT NULL,
    files         INTEGER NOT NULL DEFAULT 0,
    raw_rows      INTEGER NOT NULL DEFAULT 0,   -- 消息级原始行数
    records       INTEGER NOT NULL DEFAULT 0,   -- 去重后通话条数
    qc_volume     INTEGER NOT NULL DEFAULT 0,   -- 通过+不通过+待优化
    passed        INTEGER NOT NULL DEFAULT 0,
    failed        INTEGER NOT NULL DEFAULT 0,
    optimize      INTEGER NOT NULL DEFAULT 0,
    pending       INTEGER NOT NULL DEFAULT 0,
    business_fail INTEGER NOT NULL DEFAULT 0,
    infra_fail    INTEGER NOT NULL DEFAULT 0,
    reason_marks  INTEGER NOT NULL DEFAULT 0,   -- 分节合计（多标签重复计数）
    fingerprint   TEXT,
    project_dir   TEXT,
    ingested_at   TEXT,
    PRIMARY KEY (date, project)
);

-- 事实 2：日 × 项目 × 语言 × 版本（上游 txt 没有的维度）------------------
CREATE TABLE IF NOT EXISTS fact_family (
    date     TEXT NOT NULL,
    project  TEXT NOT NULL,
    language TEXT NOT NULL,        -- 英语 / 西语 / 未标注
    version  TEXT NOT NULL,        -- 新版本 / 老版本 / 缓存版本 / 未标注
    qc_volume INTEGER NOT NULL DEFAULT 0,
    passed    INTEGER NOT NULL DEFAULT 0,
    failed    INTEGER NOT NULL DEFAULT 0,
    optimize  INTEGER NOT NULL DEFAULT 0,
    pending   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, project, language, version)
);

-- 事实 3：日 × 项目 × 分类 × 一级原因（仅不通过，多标签各计一次）--------
CREATE TABLE IF NOT EXISTS fact_reason (
    date     TEXT NOT NULL,
    project  TEXT NOT NULL,
    category TEXT NOT NULL,        -- 业务问题 / 基建问题
    reason1  TEXT NOT NULL,
    calls    INTEGER NOT NULL DEFAULT 0,   -- 涉及通话数（去重）
    marks    INTEGER NOT NULL DEFAULT 0,   -- 标签计数（split 后）
    PRIMARY KEY (date, project, category, reason1)
);

-- 事实 4：二级原因 ------------------------------------------------------
CREATE TABLE IF NOT EXISTS fact_reason2 (
    date     TEXT NOT NULL,
    project  TEXT NOT NULL,
    category TEXT NOT NULL,
    reason1  TEXT NOT NULL,
    reason2  TEXT NOT NULL,
    calls    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (date, project, category, reason1, reason2)
);

-- 审计：与上游 txt 对账 ------------------------------------------------
CREATE TABLE IF NOT EXISTS recon (
    date    TEXT NOT NULL,
    project TEXT NOT NULL,
    metric  TEXT NOT NULL,
    expect  REAL,                  -- 日报（txt）里写的
    actual  REAL,                  -- 本层重算的
    ok      INTEGER NOT NULL,      -- 1 / 0
    note    TEXT,
    PRIMARY KEY (date, project, metric)
);

-- 审计：批次 ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS run_log (
    run_id     TEXT PRIMARY KEY,
    started_at TEXT,
    finished_at TEXT,
    dates      INTEGER,
    projects   INTEGER,
    ok         INTEGER,
    detail     TEXT
);

-- ======================================================================
-- 行情侧（第二个数据源）。同样只落「原始值」，涨跌幅、均线、波动率全在查询时算。
-- 与质检侧共用一个库：后续要做「质检质量 vs 项目节奏」这类跨源分析才不用搬数据。
-- ======================================================================

-- 维度：标的 ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dim_symbol (
    symbol     TEXT PRIMARY KEY,   -- 600519.SH / 000300.SH
    name       TEXT,
    market     TEXT,               -- SH / SZ
    kind       TEXT,               -- stock / index
    source     TEXT,               -- eastmoney / csv
    secid      TEXT,               -- 源站内部 id（1.600519），换源时可空
    first_bar  TEXT,
    last_bar   TEXT,
    updated_at TEXT
);

-- 事实 5：日 × 标的（OHLCV 原始值）-------------------------------------
CREATE TABLE IF NOT EXISTS fact_bar (
    date       TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    open       REAL NOT NULL,
    high       REAL NOT NULL,
    low        REAL NOT NULL,
    close      REAL NOT NULL,
    pre_close  REAL,
    pct_chg    REAL,               -- 源站给的涨跌幅（百分数，不是小数）
    volume     REAL,               -- 股 / 份
    amount     REAL,               -- 元
    is_final   INTEGER NOT NULL DEFAULT 1,   -- 0 = 盘中未收盘，不能当收盘价用
    source     TEXT,
    fetched_at TEXT,
    PRIMARY KEY (date, symbol)
);

-- 审计：行情质量检查（与 recon 同构，逐日逐标的留痕）-------------------
CREATE TABLE IF NOT EXISTS fact_market_check (
    date       TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    check_name TEXT NOT NULL,      -- check 是 SQL 保留字，列名不能直接用它
    level  TEXT NOT NULL,          -- error / warn
    ok     INTEGER NOT NULL,
    detail TEXT,
    PRIMARY KEY (date, symbol, check_name)
);

CREATE INDEX IF NOT EXISTS idx_fact_day_project ON fact_day_project(project, date);
CREATE INDEX IF NOT EXISTS idx_fact_reason_date ON fact_reason(date, project);
CREATE INDEX IF NOT EXISTS idx_recon_date ON recon(date, ok);
CREATE INDEX IF NOT EXISTS idx_fact_bar_symbol ON fact_bar(symbol, date);
CREATE INDEX IF NOT EXISTS idx_market_check_date ON fact_market_check(date, ok);
"""


def init_db(conn) -> None:
    """建表并写入 schema 版本。幂等。"""
    conn.executescript(DDL)
    conn.execute(
        "INSERT INTO meta(k, v) VALUES('schema_version', ?) "
        "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (SCHEMA_VERSION,),
    )
    conn.commit()
