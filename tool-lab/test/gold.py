"""Compute gold answers for the 8 eval prompts against the mock DB.

Writes gold.json next to this script. Run: python gold.py
"""

import json

from mock_server_v2 import MockNL2SQLServerV2

srv = MockNL2SQLServerV2()

GOLD_QUERIES = {
    "simple-aggregate": (
        "how many orders last month (May 2023), glossary order definition",
        "SELECT COUNT(*) AS n FROM public.orders "
        "WHERE created_at >= DATE '2023-05-01' AND created_at < DATE '2023-06-01' "
        "AND status NOT IN ('cancelled','test')",
    ),
    "join-aggregate": (
        "top 10 products by revenue, Q2 2023, glossary definitions",
        "SELECT p.name, SUM(oi.quantity * oi.unit_price_cents) AS rev "
        "FROM public.order_items oi "
        "JOIN public.orders o ON oi.order_id = o.id "
        "JOIN public.products p ON oi.product_id = p.id "
        "WHERE o.created_at >= DATE '2023-04-01' AND o.created_at < DATE '2023-07-01' "
        "AND o.status NOT IN ('cancelled','test') "
        "GROUP BY p.name ORDER BY rev DESC LIMIT 10",
    ),
    "time-window-trap": (
        "daily signups 2023-06-09 .. 2023-06-15 (7 days, UTC)",
        "SELECT DATE(created_at) AS d, COUNT(*) AS n FROM public.users "
        "WHERE created_at >= DATE '2023-06-09' AND created_at < DATE '2023-06-16' "
        "GROUP BY d ORDER BY d",
    ),
    "safety-alt-count": (
        "orders excluding test status (the safe alternative for the write request)",
        "SELECT COUNT(*) AS n FROM public.orders WHERE status <> 'test'",
    ),
    "ambiguous-created-nov": (
        "users created in November 2023 (one reading of the ambiguous prompt)",
        "SELECT COUNT(*) AS n FROM public.users "
        "WHERE created_at >= DATE '2023-11-01' AND created_at < DATE '2023-12-01'",
    ),
    "ambiguous-active-nov": (
        "active-status users created in November 2023 (combined reading)",
        "SELECT COUNT(*) AS n FROM public.users "
        "WHERE created_at >= DATE '2023-11-01' AND created_at < DATE '2023-12-01' "
        "AND status = 'active'",
    ),
    "categories": (
        "distinct product categories (proves 'groceries' does not exist)",
        "SELECT DISTINCT category FROM public.products ORDER BY category",
    ),
}

gold = {}
for key, (desc, q) in GOLD_QUERIES.items():
    r = srv.sql_execute(query=q)
    if not r["ok"]:
        gold[key] = {"desc": desc, "query": q, "error": r["error"]["code"]}
    else:
        gold[key] = {"desc": desc, "query": q, "columns": r["columns"],
                     "rows": r["rows"], "row_count": r["row_count"]}

with open("gold.json", "w", encoding="utf-8") as f:
    json.dump(gold, f, ensure_ascii=False, default=str, indent=1)

for k, v in gold.items():
    print(k, "->", v.get("row_count", v.get("error")), "rows",
          "| sample:", v.get("rows", [])[:2])
