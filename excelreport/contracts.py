# -*- coding: utf-8 -*-
"""层间数据契约。

设计参照 Databricks 的 medallion 架构（bronze 原样入库 → silver 校验清洗 →
gold 维度建模与聚合）和 Kedro 的「数据集 + 节点」组织方式：每一层只进出
明确的类型，不再靠 dict 到处传。

    SourceFile ─▶ BronzeBatch ─▶ SilverTable ─▶ GoldCube ─▶ 输出 + RunManifest
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd


@dataclass
class SourceFile:
    """一个源文件在 bronze 层的登记信息（保留出处，便于审计）。"""

    name: str
    path: Path
    rows: int = 0
    calls: int = 0
    detail: int = 0
    dist: str = ""
    mtime: date | None = None
    dataset: str = "default"
    sha256: str = ""

    def fingerprint(self) -> str:
        return self.sha256 or f"{self.name}:{self.rows}"


@dataclass
class BronzeBatch:
    """bronze：原样读入，只加出处列（_source/_row_no），不做任何清洗。"""

    frames: list[pd.DataFrame] = field(default_factory=list)
    files: list[SourceFile] = field(default_factory=list)
    # bronze 阶段顺便标准化一次，供 silver 复用，避免把文件读两遍
    std_frames: list[pd.DataFrame] = field(default_factory=list)
    mappings: list[dict] = field(default_factory=list)
    raw_columns: list[list[str]] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)

    @property
    def rows(self) -> int:
        return sum(len(f) for f in self.frames)

    @property
    def names(self) -> list[str]:
        return [f.name for f in self.files]


@dataclass
class SilverTable:
    """silver：校验、去重、标准化之后的一行一条记录。"""

    df: pd.DataFrame
    dropped_blank: int = 0
    dropped_duplicate: int = 0
    date_filtered: int = 0
    dropped_rejected_rows: int = 0
    mapping: dict[str, str] = field(default_factory=dict)
    rejected: list[str] = field(default_factory=list)
    rejected_files: set[str] = field(default_factory=set)

    @property
    def rows(self) -> int:
        return len(self.df)


@dataclass
class GoldCube:
    """gold：维度建模后的聚合结果（每项目 × 分类 × 原因 + 度量）。"""

    aggs: dict[str, Any] = field(default_factory=dict)
    detail: pd.DataFrame | None = None
    date_notes: list[str] = field(default_factory=list)

    @property
    def detail_rows(self) -> int:
        return 0 if self.detail is None else len(self.detail)


@dataclass
class CheckResult:
    """一条具名校验。severity=error 会阻断结论，warn 只提示。"""

    name: str
    severity: str            # error | warn
    passed: bool
    message: str = ""
    details: list[str] = field(default_factory=list)


@dataclass
class RunManifest:
    """一次运行的血缘与指纹：输入是什么、经过哪些阶段、产出在哪。"""

    run_id: str
    stamp: str
    started_at: str
    version: str = ""
    config_path: str = ""
    config_sha256: str = ""
    template: dict = field(default_factory=dict)
    stages: list[dict] = field(default_factory=list)
    counts: dict = field(default_factory=dict)
    checks: list[CheckResult] = field(default_factory=list)
    inputs: list[dict] = field(default_factory=list)
    outputs: dict = field(default_factory=dict)

    def stage(self, name: str, seconds: float, **extra: Any) -> None:
        self.stages.append({"stage": name, "seconds": round(seconds, 3), **extra})

    def add_check(self, check: CheckResult) -> None:
        self.checks.append(check)

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "stamp": self.stamp,
            "started_at": self.started_at,
            "version": self.version,
            "config": {"path": self.config_path, "sha256": self.config_sha256},
            "template": self.template,
            "stages": self.stages,
            "counts": self.counts,
            "checks": [
                {"name": c.name, "severity": c.severity, "passed": c.passed,
                 "message": c.message, "details": c.details}
                for c in self.checks
            ],
            "inputs": self.inputs,
            "outputs": self.outputs,
        }

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2),
                        encoding="utf-8")
        return path


def file_sha256(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            data = fh.read(chunk)
            if not data:
                break
            h.update(data)
    return h.hexdigest()[:16]


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def new_run_id(stamp: str) -> str:
    return f"{stamp}-{datetime.now():%H%M%S}"
