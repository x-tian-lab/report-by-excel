# -*- coding: utf-8 -*-
"""指标注册表：把「算什么」从代码里搬到配置里。

qlib 的因子是配置里的表达式，MetricFlow 的度量是 YAML 里的声明 —— 本层同理：
``quant/metrics.yaml`` 里加一行，报告里就多一个指标，不用改 Python。

求值是惰性的、带缓存的：一个表达式在一次运行里只算一次（qlib 的 MemCache 同款思路），
依赖按 ``$id`` 自动拓扑排序，循环依赖直接报错而不是无限递归。

基础序列（``$qc_volume`` 这些）直接来自事实表；派生指标可以引用基础序列，也可以引用
**其它派生指标**，所以 ``Mean($fail_rate, 5)`` 里的 ``$fail_rate`` 本身也是注册表里的一条。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import expr as E
from . import yaml_mini

#: 事实表里可直接当变量用的列（质检侧）
BASE_COLUMNS = (
    "qc_volume", "passed", "failed", "optimize", "pending",
    "business_fail", "infra_fail", "reason_marks", "records",
)

#: 行情侧的基础列。同一个引擎、同一套表达式，只是基础变量不同 ——
#: 所以 `quant/market_metrics.yaml` 不用重写一堆 Python。
BAR_COLUMNS = ("open", "high", "low", "close", "pre_close", "pct_chg", "volume", "amount")

FORMATS = ("percent", "pp", "num", "int", "ratio")


@dataclass
class Metric:
    id: str
    label: str
    expr: str
    fmt: str = "num"
    note: str = ""

    def format(self, value: float | None) -> str:
        if value is None:
            return "—"
        if self.fmt == "percent":
            return f"{value * 100:.2f}%"
        if self.fmt == "pp":
            return f"{value:+.2f}pp"
        if self.fmt == "int":
            return f"{int(round(value))}"
        if self.fmt == "ratio":
            return f"{value:.2f}"
        return f"{value:.2f}"


def load(path: Path, base_columns: tuple[str, ...] = BASE_COLUMNS) -> list[Metric]:
    """读指标注册表。``base_columns`` 决定哪些变量名算「基础列」而不是派生指标。"""
    base = tuple(base_columns)
    if not path.exists():
        return []
    data = yaml_mini.loads(path.read_text(encoding="utf-8"))
    items = (data or {}).get("metrics") or []
    out: list[Metric] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict) or "id" not in raw or "expr" not in raw:
            raise ValueError(f"metric 定义缺 id/expr：{raw!r}")
        mid = str(raw["id"])
        if mid in seen:
            raise ValueError(f"metric id 重复：{mid}")
        if mid in base:
            raise ValueError(f"metric id 与基础列重名：{mid}")
        fmt = str(raw.get("format") or "num")
        if fmt not in FORMATS:
            raise ValueError(f"{mid}: 未知 format={fmt}（可用 {', '.join(FORMATS)}）")
        E.compile_expr(str(raw["expr"]))          # 语法错误在加载时就炸，不要等到出报告
        out.append(Metric(mid, str(raw.get("label") or mid), str(raw["expr"]),
                          fmt, str(raw.get("note") or "")))
        seen.add(mid)

    by_id = {m.id: m for m in out}
    for m in out:                                  # 依赖必须可解析
        for dep in E.dependencies(m.expr):
            if dep not in by_id and dep not in base:
                raise ValueError(f"{m.id} 引用了未知变量 ${dep}")
    return out


def build_env(conn, project: str | None, dates: list[str]) -> dict[str, list]:
    """按日期序列取出基础变量的序列。``project=None`` 表示全部项目合计。"""
    if not dates:
        return {c: [] for c in BASE_COLUMNS}
    lo, hi = dates[0], dates[-1]
    if project:
        rows = conn.execute(
            f"""SELECT date, {', '.join(BASE_COLUMNS)} FROM fact_day_project
                WHERE project=? AND date BETWEEN ? AND ?""",
            (project, lo, hi),
        ).fetchall()
    else:
        cols = ", ".join(f"SUM({c}) {c}" for c in BASE_COLUMNS)
        rows = conn.execute(
            f"""SELECT date, {cols} FROM fact_day_project
                WHERE date BETWEEN ? AND ? GROUP BY date""",
            (lo, hi),
        ).fetchall()
    index = {r["date"]: r for r in rows}
    env: dict[str, list] = {}
    for col in BASE_COLUMNS:
        env[col] = [
            (float(index[d][col]) if d in index and index[d][col] is not None else None)
            for d in dates
        ]
    return env


def compute(env: dict[str, list], metrics: list[Metric]) -> dict[str, list]:
    """拓扑求值 + 缓存。返回 ``{id: series}``。"""
    by_id = {m.id: m for m in metrics}
    done: dict[str, list] = {}
    stack: list[str] = []

    def resolve(name: str) -> list:
        if name in done:
            return done[name]
        if name not in by_id:
            raise E.ExprError(f"未知指标 ${name}")
        if name in stack:
            raise E.ExprError(f"循环依赖：{' → '.join(stack + [name])}")
        stack.append(name)
        metric = by_id[name]
        scope = {**env, **done}
        for dep in E.dependencies(metric.expr):
            if dep in by_id and dep not in done:
                resolve(dep)
        scope = {**env, **done}
        series = E.evaluate(metric.expr, scope)
        stack.pop()
        done[name] = series
        return series

    for m in metrics:
        resolve(m.id)
    return done


def latest(series: list) -> float | None:
    return series[-1] if series else None


def snapshot(conn, project: str | None, dates: list[str],
             metrics: list[Metric]) -> dict[str, float | None]:
    """一次性拿到「截至 dates 末尾」的各指标值。"""
    env = build_env(conn, project, dates)
    computed = compute(env, metrics)
    return {m.id: latest(computed[m.id]) for m in metrics}


__all__ = ["Metric", "BASE_COLUMNS", "FORMATS", "load", "build_env", "compute",
           "latest", "snapshot"]
