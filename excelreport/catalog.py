# -*- coding: utf-8 -*-
"""数据集注册表（catalog）。

参照 Kedro 的 `catalog.yml`：把「有哪些数据源、各自长什么样」声明出来，
而不是在代码里 if-else。这样接上百个异构数据集时，只加一段配置：

    sources:
      - name: orders
        patterns: ["订单导出_*.csv"]
        sheet: null
        columns: {call_id: [order_id], result: [order_status]}   # 只补差异
      - name: events
        patterns: ["events_*.csv"]

匹配规则：按声明顺序取第一个命中；都没命中就用 default（= 全局 ingest 配置）。
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class DatasetSpec:
    name: str = "default"
    patterns: list[str] = field(default_factory=list)
    sheet: str | None = None
    columns: dict[str, list[str]] = field(default_factory=dict)
    notes: str = ""

    def matches(self, filename: str) -> bool:
        if not self.patterns:
            return False
        return any(fnmatch.fnmatch(filename.lower(), p.lower()) for p in self.patterns)


class Catalog:
    """数据集注册表 + 每个数据集的列名覆盖。"""

    def __init__(self, specs: list[DatasetSpec] | None = None):
        self.specs = specs or [DatasetSpec(name="default")]

    @classmethod
    def from_config(cls, cfg: dict) -> "Catalog":
        raw = cfg.get("sources") or []
        specs: list[DatasetSpec] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            specs.append(DatasetSpec(
                name=str(item.get("name") or f"dataset{len(specs) + 1}"),
                patterns=[str(p) for p in (item.get("patterns") or [])],
                sheet=item.get("sheet"),
                columns={k: [str(x) for x in (v or [])]
                         for k, v in (item.get("columns") or {}).items()},
                notes=str(item.get("notes") or ""),
            ))
        specs.append(DatasetSpec(name="default"))
        return cls(specs)

    def resolve(self, path: Path) -> DatasetSpec:
        for spec in self.specs:
            if spec.matches(path.name):
                return spec
        return self.specs[-1]

    def cfg_for(self, path: Path, cfg: dict) -> dict:
        """把该数据集的列名覆盖与指定 sheet 合并进配置的副本（不改原配置）。"""
        spec = self.resolve(path)
        if not spec.columns and not spec.sheet:
            return cfg
        merged = dict(cfg)
        ing = dict(cfg.get("ingest") or {})
        if spec.columns:
            cols = dict(ing.get("columns") or {})
            for role, aliases in spec.columns.items():
                cols[role] = list(aliases) + list(cols.get(role) or [])
            ing["columns"] = cols
        if spec.sheet:
            ing["_sheet"] = spec.sheet
        merged["ingest"] = ing
        return merged

    def describe(self) -> str:
        lines = [f"  数据集 {len(self.specs) - 1} 个（+ default）"]
        for spec in self.specs:
            pat = ", ".join(spec.patterns) or "（兜底）"
            lines.append(f"    {spec.name:<16} {pat}")
        return "\n".join(lines)
