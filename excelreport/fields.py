# -*- coding: utf-8 -*-
"""字段字典：把五花八门的源数据列名，认成固定的几个语义角色。

为什么不是一张中文候选清单：
    真实场景是「每天上万行、同时上百个数据集」，列名可能是
      * 英文 snake_case：order_id / order_status / order_purchase_timestamp
      * 英文 Title Case（Shopify 导出）：Id / Financial Status / Created at / Total
      * GA4 导出：event_date / event_name / event_timestamp
      * 数仓分区：dt / ds
      * 中文：记录ID / 状态 / 日期 / 分类 / 原因
      * 混合：Amount(USD) / 金额_cny / orderStatus
    所以这里做三件事：
      1) 归一化（大小写、空格、下划线、连字符、全角、BOM）
      2) 一份覆盖公开惯例的别名词典（见 FIELD_ALIASES，来源写在注释里）
      3) 匹配分三级：归一化精确 → 正则 → 包含/相似度；并给每个匹配一个「怎么认出来的」说明
    config 里的 ingest.columns.* 仍然有效，会**追加**在字典别名之后，用来补私有字段。
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

# ---------------------------------------------------------------------------
# 语义角色 → 别名
#   来源：
#     Olist（Kaggle 公开订单集） order_id / order_status / order_purchase_timestamp
#                                 payment_value / review_score / product_category_name
#     Shopify 订单导出            Id / Name / Financial Status / Fulfillment Status
#                                 Created at / Paid at / Total / Lineitem quantity
#     GA4 BigQuery 导出           event_date / event_name / event_timestamp
#     数仓分区惯例                dt / ds
#     中文业务表                  记录ID / 状态 / 结果 / 分类 / 原因 / 日期
# ---------------------------------------------------------------------------
FIELD_ALIASES: dict[str, list[str]] = {
    # 一条记录的唯一定位（去重、明细都要它）
    "call_id": [
        "id", "order_id", "record_id", "event_id", "row_id", "item_id",
        "transaction_id", "payment_id", "review_id", "uuid", "guid", "key",
        "编号", "单号", "流水号", "记录id", "订单号", "订单编号", "交易号",
    ],
    # 说明/名称（项目名、任务名常常藏在这里）
    "task_desc": [
        "name", "title", "description", "desc", "subject", "summary",
        "event_name", "task_name", "item_name", "lineitem_name", "product_name",
        "说明", "描述", "名称", "任务说明", "记录说明", "标题", "事项",
    ],
    # 实体/类型/渠道（可作为分组维度）
    "task_type": [
        "type", "record_type", "task_type", "entity_type", "source", "channel",
        "store", "vendor", "category_type", "project", "project_name",
        "类型", "记录类型", "任务类型", "项目", "项目名称", "渠道", "店铺", "来源",
    ],
    # 结果/状态（量化分桶的核心）
    "result": [
        "status", "state", "result", "outcome", "conclusion", "verdict",
        "order_status", "financial_status", "fulfillment_status",
        "payment_status", "review_status", "risk_level", "kind",
        "状态", "结果", "结论", "判定", "审核状态", "处理结果", "风险等级",
    ],
    # 一级分类（对应模板里的「分组」）
    "category": [
        "category", "product_category_name", "class", "label", "dimension",
        "group", "segment", "problem_type", "issue_type", "reason_type",
        "分类", "品类", "类别", "类型", "问题分类", "一级分类", "分组", "维度",
    ],
    # 一级原因（落到模板分组的子行）
    "reason1": [
        "reason", "cause", "root_cause", "reason_code", "failure_reason",
        "error_type", "issue", "problem", "sub_category", "second_category",
        "原因", "归因", "一级原因", "失败原因", "问题原因", "二级分类",
    ],
    # 二级原因（更细的落点）
    "reason2": [
        "reason_detail", "detail_reason", "sub_reason", "second_reason",
        "root_cause_detail", "error_detail",
        "二级原因", "细分原因", "具体原因", "详细原因",
    ],
    # 备注
    "note": [
        "note", "notes", "comment", "comments", "remark", "remarks", "memo",
        "备注", "说明", "批评", "意见",
    ],
    # 复核
    "review": [
        "review", "review_result", "audit_result", "checked", "reviewed",
        "复核", "复核结果", "复核准确", "审核", "校对",
    ],
    "review_note": [
        "review_note", "review_comment", "audit_note",
        "复核备注", "复核说明",
    ],
    # 业务日期 / 分区日期（日期过滤靠它）
    "date_col": [
        "date", "dt", "ds", "day", "business_date", "stat_date", "stat_dt",
        "event_date", "created_at", "created", "create_time", "updated_at",
        "paid_at", "paid_at_utc", "fulfilled_at", "canceled_at",
        "order_purchase_timestamp", "order_delivered_customer_date",
        "order_estimated_delivery_date", "event_timestamp", "timestamp", "ts",
        "日期", "数据日期", "统计日期", "业务日期", "账单日期", "创建时间",
        "下单时间", "支付时间", "时间",
    ],
}

# 正则补充：命中「像这些结构」的列名（顺序在精确匹配之后）
# 注意：这里匹配的是**归一化后**的列名（已去掉下划线/空格），所以不要写 "_"
FIELD_PATTERNS: dict[str, list[str]] = {
    "call_id": [r"^.{2,}id$", r"uuid$", r"(?:key|no)$", r"(?:编号|单号|流水号)$"],
    "date_col": [
        r"^(?:dt|ds)\d*$",
        r"(?:date|time|timestamp|at|ts)$",
        r"(?:日期|时间)$",
    ],
    "result": [r"(?:status|state|result|outcome|conclusion)$", r"(?:状态|结果|结论)$"],
    "category": [r"(?:category|type|class|label|dimension)$", r"(?:分类|类别|类型)$"],
    "reason1": [r"(?:reason|cause|issue|problem)$", r"(?:原因|归因)$"],
    "note": [r"(?:note|comment|remark|memo)s?$", r"(?:备注|说明)$"],
    "task_desc": [r"(?:name|title|subject|description)$", r"(?:名称|说明|描述)$"],
}

# 明显不该被当成业务字段的列（导出里的辅助列）
IGNORED_HINTS = {
    "", "unnamed: 0", "index", "row", "序号", "列1", "column1",
}


def normalize_column(name: object) -> str:
    """列名归一化：全角转半角、去 BOM、小写、去掉空格/下划线/连字符/点。"""
    s = str(name if name is not None else "")
    s = unicodedata.normalize("NFKC", s).lstrip("\ufeff")
    s = s.strip().lower()
    s = re.sub(r"[\s_\-./\\()\[\]{}（）【】]+", "", s)
    s = re.sub(r":\s*$", "", s)
    return s


def _similar(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _build_index(overrides: dict[str, list[str]] | None) -> dict[str, list[str]]:
    """字典 + 使用者自定义别名（自定义排在前面，优先匹配）。"""
    index: dict[str, list[str]] = {}
    for role, names in FIELD_ALIASES.items():
        index[role] = list(names)
    for role, names in (overrides or {}).items():
        if role in index:
            index[role] = [str(n) for n in names] + index[role]
        else:
            index[role] = [str(n) for n in names]
    return index


def resolve_fields(columns: list[str], overrides: dict[str, list[str]] | None = None,
                   min_similarity: float = 0.82) -> dict[str, dict]:
    """把列名分配到语义角色。

    分四轮，前一轮的结果不会被后一轮覆盖（避免短列名被别名的子串抢走，
    比如 `dt` 被 `record_type` 的 "contains" 命中）：
      1) 归一化后完全相等
      2) 正则形态（dt / event_date / *_at / 中文后缀…）
      3) 互为子串（要求长度 ≥ 3，避免 dt ⊂ recordtype 这种误判）
      4) 相似度 ≥ min_similarity（拼写差异）

    返回 {role: {"column", "matched", "how", "score"}}；一个列只会被分配一次。
    """
    index = _build_index(overrides)
    explicit = {r: [str(x) for x in (v or [])]
                for r, v in (overrides or {}).items() if v}
    norm_map: list[tuple[str, str]] = [(c, normalize_column(c)) for c in columns]
    usable = [(c, n) for c, n in norm_map if n and n not in IGNORED_HINTS]
    used: set[str] = set()
    out: dict[str, dict] = {}

    def take(role: str, column: str, matched: str, how: str, score: float) -> None:
        out[role] = {"column": column, "matched": matched, "how": how,
                     "score": round(score, 3)}
        used.add(column)

    def run_passes(alias_map: dict[str, list[str]]) -> None:
        alias_norm = {role: [(a, normalize_column(a)) for a in aliases]
                      for role, aliases in alias_map.items()
                      if role not in out}

        # 1) 完全相等
        for role, pairs in alias_norm.items():
            if role in out:
                continue
            for original, normed in usable:
                if original in used:
                    continue
                for alias, a_norm in pairs:
                    if a_norm and normed == a_norm:
                        take(role, original, alias, "exact", 1.0)
                        break
                if role in out:
                    break

        # 2) 正则形态
        for role, patterns in FIELD_PATTERNS.items():
            if role in out or role not in alias_map:
                continue
            for pattern in patterns:
                rx = re.compile(pattern)
                hit = next(((c, n) for c, n in usable
                            if c not in used and rx.search(n)), None)
                if hit:
                    take(role, hit[0], pattern, "pattern", 0.85)
                    break

        # 3) 互为子串（长度 ≥ 3）
        for role, pairs in alias_norm.items():
            if role in out:
                continue
            best = None
            for original, normed in usable:
                if original in used or len(normed) < 3:
                    continue
                for alias, a_norm in pairs:
                    # 列名侧仍要求 >=3，别名侧放宽到 2：
                    # 「项目」这种两字别名要能命中「所属项目」
                    if len(a_norm) < 2:
                        continue
                    if a_norm == normed:
                        score = 1.0
                    elif a_norm in normed or normed in a_norm:
                        short, long_ = sorted((len(a_norm), len(normed)))
                        score = 0.80 + 0.15 * (short / max(long_, 1))
                    else:
                        continue
                    if best is None or score > best[0]:
                        best = (score, original, alias)
            if best:
                take(role, best[1], best[2], "contains", best[0])

        # 4) 相似度兜底
        for role, pairs in alias_norm.items():
            if role in out:
                continue
            best = None
            for original, normed in usable:
                if original in used or len(normed) < 4:
                    continue
                for alias, a_norm in pairs:
                    if len(a_norm) < 4:
                        continue
                    score = _similar(normed, a_norm)
                    if score >= min_similarity and (best is None or score > best[0]):
                        best = (score, original, alias)
            if best:
                take(role, best[1], best[2], "fuzzy", best[0])

    # 第一轮：只用配置里显式写明的别名
    #   —— 用户既然指定了 task_type=[业务线]，就不能让字典把 "Type" 列抢去当 task_type。
    run_passes(explicit)
    # 第二轮：没被显式指定的角色，才用「字典 + 配置」的完整别名表
    run_passes(index)
    return out


def describe_resolution(resolved: dict[str, dict]) -> str:
    """一行一个角色，打印「原列名 ← 怎么认出来的」，用于 --inspect / --scan。"""
    if not resolved:
        return "  (没有认出任何列)"
    lines = []
    for role, info in resolved.items():
        lines.append(f"  {role:<12} ← {info['column']!r:<32} "
                     f"[{info['how']} {info['score']}]")
    return "\n".join(lines)
