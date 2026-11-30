# -*- coding: utf-8 -*-
"""字段字典的回归测试：用公开数据集的真实表头验证「能不能认出来」。

覆盖：
  * Olist（Kaggle 公开订单集）
  * Shopify 订单导出（Title Case + 空格）
  * GA4 BigQuery 导出（event_*）
  * 数仓分区（dt）
  * 中文业务表头
  * 私有脏列名（orderStatus / Amount(USD) / 金额_cny）

跑：python tests/test_fields.py
"""

import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from excelreport.fields import normalize_column, resolve_fields  # noqa: E402

CASES = {
    "Olist 订单集": (
        ["order_id", "customer_id", "order_status", "order_purchase_timestamp",
         "order_delivered_customer_date", "payment_value", "review_score"],
        {"call_id": "order_id", "result": "order_status",
         "date_col": "order_purchase_timestamp"},
    ),
    "Shopify 订单导出": (
        ["Id", "Name", "Email", "Financial Status", "Fulfillment Status",
         "Created at", "Paid at", "Total", "Lineitem quantity"],
        {"call_id": "Id", "task_desc": "Name", "result": "Financial Status",
         "date_col": "Created at"},
    ),
    "GA4 导出": (
        ["event_date", "event_name", "event_timestamp", "user_id", "session_id"],
        {"call_id": "user_id", "task_desc": "event_name", "date_col": "event_date"},
    ),
    "数仓分区表": (
        ["dt", "metric_name", "dimension", "value", "status"],
        {"date_col": "dt", "task_desc": "metric_name", "category": "dimension",
         "result": "status"},
    ),
    "中文业务表": (
        ["记录ID", "记录说明", "结果", "分类", "一级原因", "二级原因", "备注", "数据日期"],
        {"call_id": "记录ID", "task_desc": "记录说明", "result": "结果",
         "category": "分类", "reason1": "一级原因", "reason2": "二级原因",
         "note": "备注", "date_col": "数据日期"},
    ),
    "脏列名": (
        ["orderStatus", "Amount(USD)", "金额_cny", "创建时间", "记录编号"],
        {"result": "orderStatus", "date_col": "创建时间", "call_id": "记录编号"},
    ),
}

FAILS: list[str] = []


def main() -> int:
    print(f"字段字典：{len(CASES)} 组真实表头用例\n")
    for name, (columns, expect) in CASES.items():
        resolved = resolve_fields(columns)
        print(f"[{name}]")
        for role, want in expect.items():
            got = (resolved.get(role) or {}).get("column")
            how = (resolved.get(role) or {}).get("how", "-")
            ok = got == want
            print(f"  [{'OK' if ok else 'FAIL'}] {role:<10} 期望 {want!r:<28} 实际 {got!r:<28} ({how})")
            if not ok:
                FAILS.append(f"{name}/{role}")
        print()

    # 归一化本身
    print("[归一化]")
    for raw, want in ((" Order ID ", "orderid"), ("order_id", "orderid"),
                      ("OrderStatus", "orderstatus"), ("金额（CNY）", "金额cny"),
                      ("\ufeffid", "id")):
        got = normalize_column(raw)
        ok = got == want
        print(f"  [{'OK' if ok else 'FAIL'}] {raw!r:<18} → {got!r}")
        if not ok:
            FAILS.append(f"normalize:{raw}")

    print("\n" + "=" * 60)
    if FAILS:
        print(f"失败 {len(FAILS)} 项: {FAILS}")
        return 1
    print("全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
