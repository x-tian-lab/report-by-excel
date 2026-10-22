# -*- coding: utf-8 -*-
"""基准测试用的数据集原型：字段名取自公开数据集，值由脚本生成。

字段来源（真实 schema，未改列名）：
  金融
    lending_club  Lending Club 贷款数据：id / loan_amnt / grade / purpose / loan_status / issue_d
    card_fraud    UCI 信用卡欺诈：Time / V1..V5 / Amount / Class
    sec_num       SEC 财报数据集（num.txt）：adsh / tag / ddate / qtrs / uom / value
  制造
    ai4i          UCI AI4I 2020 预测性维护：UDI / Product ID / Type / Air temperature [K] /
                  Process temperature [K] / Rotational speed [rpm] / Torque [Nm] /
                  Tool wear [min] / Machine failure
    oee_line      OEE 产线：timestamp / line_id / shift / product_code /
                  planned_qty / produced_qty / scrap_qty / downtime_min / status
    sensor_alarm  设备遥测：machine_id / ts / sensor / value / alarm

每个原型额外带一列「业务线」（值 = 模板列名 项目A..项目K），
这是模板列的来源；真实场景里对应「业务线/项目/渠道」这类维度。
所以本基准测的是：异构列名 → 认列 → 去重 → 日期过滤 → 聚合 → 写模板 的规模表现，
数值是合成的，字段结构来自上面这些公开数据集。
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta

PROJECTS = [f"项目{c}" for c in "ABCDEFGHIJK"]
LINE_COL = "业务线"


@dataclass
class Archetype:
    name: str
    domain: str
    columns: list[str]                     # 文件里真实出现的列
    columns_map: dict[str, list[str]]      # 角色 → 列名（喂给 config.sources[].columns）
    result_pass: list[str]
    result_fail: list[str]
    result_optimize: list[str]
    faithful: bool = True                  # 列名是否与公开数据集一致
    note: str = ""


ARCHETYPES: list[Archetype] = [
    Archetype(
        name="lending_club", domain="finance",
        columns=["id", "loan_amnt", "grade", "purpose", "loan_status", "issue_d", LINE_COL],
        columns_map={"call_id": ["id"], "task_type": [LINE_COL],
                     "result": ["loan_status"], "category": ["grade"],
                     "reason1": ["purpose"], "date": ["issue_d"]},
        result_pass=["fully paid"], result_fail=["charged off"],
        result_optimize=["current"], faithful=True,
        note="列名同 Lending Club；loan_status 三态正好对应 通过/不通过/待定"),
    Archetype(
        name="card_fraud", domain="finance",
        columns=["Time", "V1", "V2", "V3", "Amount", "Class", LINE_COL],
        columns_map={"task_type": [LINE_COL], "result": ["Class"],
                     "reason1": ["Class"]},
        result_pass=["0"], result_fail=["1"], result_optimize=[], faithful=True,
        note="同 UCI 信用卡欺诈；无唯一 ID（测「没有 ID 时不去重」）、无日期列"),
    Archetype(
        name="sec_num", domain="finance",
        columns=["adsh", "tag", "ddate", "qtrs", "uom", "value", LINE_COL],
        columns_map={"call_id": ["adsh"], "task_type": [LINE_COL],
                     "category": ["tag"], "date": ["ddate"]},
        result_pass=[], result_fail=[], result_optimize=[], faithful=True,
        note="同 SEC 财报数据集；没有「结果列」→ 应被单文件隔离跳过，而不是拖垮整批"),
    Archetype(
        name="ai4i", domain="manufacturing",
        columns=["UDI", "Product ID", "Type", "Air temperature [K]",
                 "Process temperature [K]", "Rotational speed [rpm]",
                 "Torque [Nm]", "Tool wear [min]", "Machine failure", LINE_COL],
        columns_map={"call_id": ["UDI"], "task_type": [LINE_COL],
                     "result": ["Machine failure"], "category": ["Type"],
                     "reason1": ["Machine failure"]},
        result_pass=["0"], result_fail=["1"], result_optimize=[], faithful=True,
        note="同 UCI AI4I 2020；带空格的列名 + 方括号单位，正好压字段字典"),
    Archetype(
        name="oee_line", domain="manufacturing",
        columns=["record_id", "timestamp", "line_id", "shift", "product_code", "planned_qty",
                 "produced_qty", "scrap_qty", "downtime_min", "status", LINE_COL],
        columns_map={"call_id": ["record_id"], "task_type": [LINE_COL],
                     "result": ["status"], "category": ["shift"],
                     "reason1": ["product_code"], "date": ["timestamp"]},
        result_pass=["ok"], result_fail=["scrap"],
        result_optimize=["stop"], faithful=False,
        note="OEE 产线常见结构（列名为合理复刻，不来自单一公开数据集）"),
    Archetype(
        name="sensor_alarm", domain="manufacturing",
        columns=["record_id", "machine_id", "ts", "sensor", "value", "alarm", LINE_COL],
        columns_map={"call_id": ["record_id"], "task_type": [LINE_COL],
                     "result": ["alarm"], "category": ["sensor"],
                     "reason1": ["alarm"], "date": ["ts"]},
        result_pass=["0"], result_fail=["1"], result_optimize=[], faithful=True,
        note="设备遥测长表；machine_id 大量重复 → 压去重性能"),
]


def _day(seed: int) -> date:
    return date(2026, 10, 21) - timedelta(days=seed % 3)


def generate(arch: Archetype, n_rows: int, seed: int, project: str) -> list[dict]:
    """按原型造 n_rows 行。数值随机，字段结构与取值域按原型约束。"""
    rnd = random.Random(seed)
    rows: list[dict] = []
    for i in range(n_rows):
        r = rnd.random()
        d = _day(rnd.randrange(3))
        if arch.name == "lending_club":
            status = "Fully Paid" if r < 0.72 else ("Charged Off" if r < 0.95 else "Current")
            row = {"id": f"{seed}-{i}", "loan_amnt": rnd.randrange(1000, 40000, 500),
                   "grade": rnd.choice(list("ABCDEFG")), "purpose": rnd.choice(
                       ["debt_consolidation", "credit_card", "home_improvement", "other"]),
                   "loan_status": status, "issue_d": d.isoformat()}
        elif arch.name == "card_fraud":
            row = {"Time": i, "V1": round(rnd.uniform(-3, 3), 4),
                   "V2": round(rnd.uniform(-3, 3), 4), "V3": round(rnd.uniform(-3, 3), 4),
                   "Amount": round(rnd.uniform(1, 2000), 2),
                   "Class": "1" if r < 0.002 else "0"}
        elif arch.name == "sec_num":
            row = {"adsh": f"{seed:04d}-{i % 50}", "tag": rnd.choice(
                       ["Assets", "Revenues", "NetIncomeLoss", "Liabilities"]),
                   "ddate": d.strftime("%Y%m%d"), "qtrs": rnd.choice([0, 1, 4]),
                   "uom": "USD", "value": rnd.randrange(1000, 10_000_000)}
        elif arch.name == "ai4i":
            # 真实 AI4I 只有少数几种产品型号（不是每行唯一），
            # 这样才能暴露「把非唯一列当实体键」的问题
            row = {"UDI": f"{seed}-{i}",
                   "Product ID": rnd.choice(["M14855", "M14933", "M14948",
                                             "M14963", "M14979", "M15003"]),
                   "Type": rnd.choice(list("LMH")),
                   "Air temperature [K]": round(rnd.uniform(295, 305), 1),
                   "Process temperature [K]": round(rnd.uniform(305, 315), 1),
                   "Rotational speed [rpm]": rnd.randrange(1100, 2900),
                   "Torque [Nm]": round(rnd.uniform(10, 80), 1),
                   "Tool wear [min]": rnd.randrange(0, 250),
                   "Machine failure": "1" if r < 0.034 else "0"}
        elif arch.name == "oee_line":
            row = {"record_id": f"{seed}-{i}", "timestamp": f"{d} {rnd.randrange(6, 22):02d}:00:00",
                   "line_id": f"L{rnd.randrange(1, 40)}",
                   "shift": rnd.choice(["A", "B", "C"]),
                   "product_code": rnd.choice(["P100", "P200", "P300"]),
                   "planned_qty": 1000, "produced_qty": rnd.randrange(700, 1000),
                   "scrap_qty": rnd.randrange(0, 60),
                   "downtime_min": rnd.randrange(0, 90),
                   "status": "Ok" if r < 0.86 else ("Scrap" if r < 0.96 else "Stop")}
        else:  # sensor_alarm
            row = {"record_id": f"{seed}-{i}", "machine_id": f"M{rnd.randrange(1, 25)}",
                   "ts": f"{d} {rnd.randrange(0, 24):02d}:00:00",
                   "sensor": rnd.choice(["temp", "vibration", "pressure", "current"]),
                   "value": round(rnd.uniform(0, 100), 2),
                   "alarm": "1" if r < 0.08 else "0"}
        row[LINE_COL] = project
        rows.append(row)
    return rows
