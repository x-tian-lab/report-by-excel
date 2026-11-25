# -*- coding: utf-8 -*-
"""口径内核：把消息级 CSV 折成「一条通话一个结论」。

**这一段必须和 ``excelreport.case_summary`` 逐字对齐**，否则中间层的数和每天
发出去的日报就对不上。对齐方式：复刻 → 用 txt 对账（见 :mod:`quant.ingest`）。
上游改了口径，这里对账会立刻红，而不是悄悄产出一套新数。

复刻的规则（与上游一致）：
1. 同一文件内按 ``(通话ID, 任务说明)`` 去重 —— 消息级导出一通话几十行；
2. 结果只有四种：通过 / 不通过 / 待优化，其余（含空白、待质检）一律归「待质检」；
3. 质检量 = 通过 + 不通过 + 待优化（不含待质检）；
4. 分类多值按 ``,，;；、`` 拆，含「业务」或「体验」→ 业务问题，含「基建」→ 基建问题；
5. 一级原因先按语义归边（ASR/延时/API/TTS… → 基建，Prompt/SOP/话术… → 业务），
   归不了再按分类顺序对位；某条通话同时命中两边时**两边都计**；
6. 分类里写了某边但原因没落过去时补「其他问题」（基建）/ 原因本身（业务）。
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass, field
from pathlib import Path

CAT_BUSINESS = "业务问题"
CAT_INFRA = "基建问题"
CAT_ORDER = (CAT_BUSINESS, CAT_INFRA)

RESULT_PASS = "通过"
RESULT_FAIL = "不通过"
RESULT_OPT = "待优化"
RESULT_PENDING = "待质检"
RESULTS = (RESULT_PASS, RESULT_FAIL, RESULT_OPT, RESULT_PENDING)

#: 列名别名（与上游 case_summary._COLUMN_ALIASES 等价，顺序即优先级）
COLUMN_ALIASES = {
    "call_id": ("通话ID", "通话id", "通话 ID", "call_id", "Call ID"),
    "task": ("任务说明", "任务", "task_desc", "task"),
    "result": ("质检结果", "审核结果", "结果", "result"),
    "category": ("问题类型", "分类", "category"),
    "reason1": ("一级原因", "原因", "reason1"),
    "reason2": ("二级原因", "子原因", "reason2"),
    "note": ("质检备注", "备注", "质检意见", "note"),
}

INFRA_HINTS = ("asr", "延时", "延迟", "打转", "api", "tts", "打断")
BUSINESS_HINTS = ("prompt", "sop", "转人工", "话术")

_TASK_NAME_RE = re.compile(r"【([^】]+)】")
_MULTI_RE = re.compile(r"[,，;；、]")
_LANG_RE = re.compile(r"(英语|西语|中文|葡语|法语|德语|日语)")
_VER_RE = re.compile(r"(新版本|老版本|缓存版本)")


# ---------------------------------------------------------------- 基础清洗
def text(value: object) -> str:
    """单元格转字符串：去 BOM、换行压空格、去首尾空白、吞掉 'nan'。"""
    raw = "" if value is None else str(value)
    raw = raw.replace("\ufeff", "")
    raw = re.sub(r"[\r\n]+", " ", raw).strip()
    return "" if raw.lower() == "nan" else raw


def norm(value: object) -> str:
    return re.sub(r"\s+", "", text(value)).replace("\ufeff", "")


def split_multi(value: object) -> list[str]:
    raw = text(value)
    if not raw:
        return []
    return [p.strip() for p in _MULTI_RE.split(raw) if p.strip()]


def canon_category(value: str) -> str:
    key = norm(value)
    if "业务" in key or "体验" in key:
        return CAT_BUSINESS
    if "基建" in key:
        return CAT_INFRA
    return key or CAT_BUSINESS


def dedupe(values: list[str]) -> list[str]:
    out: list[str] = []
    for v in values:
        if v not in out:
            out.append(v)
    return out


def guess_reason_category(reason: str, categories: list[str], index: int) -> str:
    key = norm(reason).lower()
    if any(h in key for h in INFRA_HINTS):
        return CAT_INFRA
    if any(h in key for h in BUSINESS_HINTS):
        return CAT_BUSINESS
    if len(categories) == 1:
        return categories[0]
    if index < len(categories):
        return categories[index]
    return categories[-1] if categories else CAT_BUSINESS


# ---------------------------------------------------------------- 记录结构
@dataclass
class CallRecord:
    """一条去重后的通话结论。"""

    call_id: str
    project: str
    language: str
    version: str
    result: str
    cats: list[str] = field(default_factory=list)      # 规范化后的分类
    reasons: list[str] = field(default_factory=list)   # 拆开的一级原因
    business: list[str] = field(default_factory=list)  # 归到业务的原因
    infra: list[str] = field(default_factory=list)     # 归到基建的原因
    reason2: str = ""

    @property
    def is_fail(self) -> bool:
        return self.result == RESULT_FAIL

    def has_cat(self, cat: str) -> bool:
        return cat in self.cats

    def reasons_of(self, cat: str) -> list[str]:
        return self.business if cat == CAT_BUSINESS else self.infra


def parse_project(task: str) -> tuple[str, str]:
    """从【…】里解析 (语言, 版本)；上游 txt 没有用到的两个维度。"""
    m = _TASK_NAME_RE.search(task or "")
    name = m.group(1) if m else (task or "")
    lang = _LANG_RE.search(name)
    ver = _VER_RE.search(name)
    return (lang.group(1) if lang else "未标注", ver.group(1) if ver else "未标注")


def build_record(row: dict, cols: dict, project: str) -> CallRecord | None:
    call_id = text(row.get(cols.get("call_id", ""), ""))
    if not call_id:
        return None
    task = text(row.get(cols.get("task", ""), ""))
    raw_result = text(row.get(cols.get("result", ""), ""))
    result = raw_result if raw_result in RESULTS else RESULT_PENDING

    category_raw = text(row.get(cols.get("category", ""), ""))
    reason1_raw = text(row.get(cols.get("reason1", ""), ""))
    reason2_raw = text(row.get(cols.get("reason2", ""), ""))

    cats = [canon_category(c) for c in split_multi(category_raw)]
    reasons = split_multi(reason1_raw)

    business: list[str] = []
    infra: list[str] = []
    for i, reason in enumerate(reasons):
        if guess_reason_category(reason, cats, i) == CAT_INFRA:
            infra.append(reason)
        else:
            business.append(reason)
    business, infra = dedupe(business), dedupe(infra)

    # 分类里写了但原因没落过去 → 兜底（与上游同）
    if CAT_BUSINESS in cats and not business:
        business = dedupe(reasons) or ["未标注一级原因"]
    if CAT_INFRA in cats and not infra:
        infra = ["其他问题"]

    reason2 = split_multi(reason2_raw)
    lang, ver = parse_project(task)
    return CallRecord(
        call_id=call_id,
        project=project,
        language=lang,
        version=ver,
        result=result,
        cats=cats,
        reasons=reasons,
        business=business,
        infra=infra,
        reason2=reason2[0] if reason2 else "其他",
    )


# ---------------------------------------------------------------- 读文件
def read_csv_rows(path: Path) -> tuple[list[dict], list[str]]:
    """读 CSV，返回 (行字典列表, 列名列表)。编码按 utf-8-sig → utf-8 → gb18030 退。"""
    last_err: Exception | None = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            with path.open("r", encoding=enc, newline="") as fh:
                reader = csv.DictReader(fh)
                rows = [r for r in reader]
                cols = list(reader.fieldnames or [])
            return rows, cols
        except UnicodeDecodeError as exc:
            last_err = exc
            continue
    raise ValueError(f"{path.name}: 无法识别编码（试过 utf-8-sig/utf-8/gb18030）") from last_err


def pick_columns(columns: list[str]) -> dict[str, str]:
    """列名归一化后按别名优先级认角色。"""
    table = {norm(c): c for c in columns}
    mapping: dict[str, str] = {}
    for key, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if norm(alias) in table:
                mapping[key] = table[norm(alias)]
                break
    missing = [k for k in ("call_id", "task", "result") if k not in mapping]
    if missing:
        raise ValueError(f"缺少必要列 {missing}；实际列={columns}")
    for key in ("category", "reason1", "reason2", "note"):
        mapping.setdefault(key, "")
    return mapping


def load_project_dir(project_dir: Path, project: str) -> tuple[list[CallRecord], dict]:
    """读一个项目目录下的所有导出文件，跨文件按 (通话ID, 任务说明) 去重。

    返回 (记录列表, 统计信息)。``原始数据.xlsx`` 这类整理稿不含全量导出，
    只认 ``*.csv``；没有 csv 时给出提示，绝不拿整理稿冒充全量。
    """
    files = sorted(p for p in project_dir.glob("*.csv") if p.is_file() and not p.name.startswith("~$"))
    stats = {"files": len(files), "raw_rows": 0, "skipped": []}
    if not files:
        stats["skipped"].append(f"{project}: 目录里没有 csv（只有整理稿），跳过")
        return [], stats

    records: list[CallRecord] = []
    seen: set[tuple[str, str]] = set()
    for path in files:
        rows, cols = read_csv_rows(path)
        mapping = pick_columns(cols)
        stats["raw_rows"] += len(rows)
        for row in rows:
            rec = build_record(row, mapping, project)
            if rec is None:
                continue
            key = (rec.call_id, text(row.get(mapping.get("task", ""), "")))
            if key in seen:
                continue
            seen.add(key)
            records.append(rec)
    return records, stats
