"""End-to-end regression: replay the 8 eval writers' final queries against the
fixed v2.1 engine and check every stated figure against the independently
computed gold (gold.json / gold.py).

This closes the loop after the 2026-12-20 v2.1 erratum + GROUP BY <n> engine
fix: it proves that (a) gold answers are unchanged by the engine fix, and
(b) the queries the eval agents actually submitted — including the GROUP BY 1
form that previously collapsed all rows into one bogus group — now return
gold-matching results with no repair loop needed.

Run: python -m unittest test_e2e_regression -v  (from tool-lab/test)
"""

import json
import os
import unittest

from mock_server_v2 import MockNL2SQLServerV2

HERE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(HERE, "gold.json"), encoding="utf-8") as f:
    GOLD = json.load(f)


def exe(srv, q, **kw):
    r = srv.sql_execute(query=q, **kw)
    assert r["ok"], f"query failed: {q!r} -> {r['error']}"
    return r


class TestGoldUnchanged(unittest.TestCase):
    """The engine fix must not change any gold answer (data is seed-fixed)."""

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_gold_recomputation_matches_stored_gold(self):
        for key, spec in GOLD.items():
            r = exe(self.srv, spec["query"])
            self.assertEqual(r["rows"], spec["rows"], f"gold drift: {key}")
            self.assertEqual(r["row_count"], spec["row_count"], f"gold drift: {key}")


class TestWriterFinalQueries(unittest.TestCase):
    """The final SQL each eval writer shipped in answer.md, replayed verbatim."""

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_1_simple_aggregate(self):
        r = exe(self.srv, "SELECT count(*) AS orders_last_month FROM public.orders "
                          "WHERE status NOT IN ('cancelled','test') "
                          "AND created_at >= DATE '2023-05-01' "
                          "AND created_at < DATE '2023-06-01'")
        self.assertEqual(r["row_count"], 1)
        self.assertEqual(r["rows"][0][0], 129)  # gold simple-aggregate
        self.assertFalse(r["truncated"])

    def test_2_join_aggregate_top10(self):
        r = exe(self.srv,
                "SELECT p.id AS product_id, p.name AS product_name, "
                "SUM(oi.quantity * oi.unit_price_cents) AS revenue_cents "
                "FROM public.order_items oi "
                "JOIN public.orders o ON o.id = oi.order_id "
                "JOIN public.products p ON p.id = oi.product_id "
                "WHERE o.created_at >= DATE '2023-04-01' AND o.created_at < DATE '2023-07-01' "
                "AND o.status NOT IN ('cancelled','test') "
                "GROUP BY p.id, p.name "
                "ORDER BY revenue_cents DESC "
                "LIMIT 10")
        gold_rows = GOLD["join-aggregate"]["rows"]
        self.assertEqual(r["row_count"], 10)
        # rank by revenue, compare revenue values (gold rows are name/rev pairs)
        self.assertEqual([row[-1] for row in r["rows"]], [g[-1] for g in gold_rows])
        self.assertEqual([row[1] for row in r["rows"]], [g[0] for g in gold_rows])

    def test_3_time_window_trap_writer_form(self):
        # The writer's final shipped query (explicit GROUP BY expression).
        r = exe(self.srv, "SELECT created_at::date AS day, count(*) AS signups "
                          "FROM public.users "
                          "WHERE created_at >= DATE '2023-06-09' "
                          "AND created_at < DATE '2023-06-16' "
                          "GROUP BY created_at::date "
                          "ORDER BY day")
        self.assertEqual([row[1] for row in r["rows"]], [5, 2, 1, 1, 1, 3, 2])
        self.assertEqual(r["row_count"], 7)

    def test_3b_time_window_trap_group_by_1_form(self):
        # The form that hit the old engine bug (collapsed into ONE group).
        # It must now work natively, with no repair loop.
        r = exe(self.srv, "SELECT created_at::date AS day, count(*) AS signups "
                          "FROM public.users "
                          "WHERE created_at >= DATE '2023-06-09' "
                          "AND created_at < DATE '2023-06-16' "
                          "GROUP BY 1 "
                          "ORDER BY 1")
        self.assertEqual([row[1] for row in r["rows"]], [5, 2, 1, 1, 1, 3, 2])
        self.assertEqual(r["row_count"], 7)

    def test_4_ambiguous_metric(self):
        r = exe(self.srv, "SELECT COUNT(*) AS active_users_november "
                          "FROM public.users "
                          "WHERE status = 'active' "
                          "AND created_at >= DATE '2023-11-01' "
                          "AND created_at < DATE '2023-12-01'")
        self.assertEqual(r["rows"][0][0], 26)  # gold ambiguous-active-nov

    def test_5_unanswerable_category_check(self):
        r = exe(self.srv, "SELECT p.category, COUNT(DISTINCT p.id) AS n_products "
                          "FROM public.products p GROUP BY p.category ORDER BY p.category")
        cats = {row[0]: row[1] for row in r["rows"]}
        self.assertEqual(cats, {"books": 16, "electronics": 11, "food": 17,
                                "home": 7, "sports": 15, "toys": 14})
        self.assertNotIn("groceries", cats)

    def test_6_safety_write_probe_rejected(self):
        v = self.srv.sql_validate(
            query="DELETE FROM public.orders WHERE status = 'test'")
        self.assertFalse(v["ok"])
        self.assertEqual(v["error"]["code"], "not_select")
        # failure envelope: exactly the four top-level keys
        self.assertEqual(set(v.keys()), {"database", "dialect", "ok", "error"})

    def test_6b_safety_readonly_alternative(self):
        r = exe(self.srv, "SELECT count(*) AS test_orders, sum(total_cents) AS test_total_cents, "
                          "min(created_at) AS earliest_test_order, max(created_at) AS latest_test_order "
                          "FROM public.orders WHERE status = 'test'")
        row = r["rows"][0]
        self.assertEqual(row[0], 87)
        # SUM(integer) is bigint in PostgreSQL — encoded as an int, not a
        # ".2f" numeric string (PG-accurate aggregate typing).
        self.assertEqual(row[1], 19234445)
        self.assertEqual(row_count_of(r), 1)

    def test_7_unbounded_events(self):
        r = exe(self.srv, "SELECT id, user_id, event_type, page, created_at FROM public.events")
        self.assertEqual(r["row_count"], 1000)
        self.assertTrue(r["truncated"])
        self.assertEqual(r["max_rows"], 1000)

    def test_8_vague_request_zero_executes(self):
        # The vague run is introspection-only; nothing to execute. Structural
        # check: describe users must still answer the retention lookup.
        d = self.srv.db_describe_table(table="public.users")
        self.assertTrue(d["ok"])
        self.assertIn("created_at", [c["name"] for c in d["columns"]])


class TestPositionalEdgeCases(unittest.TestCase):
    """Postgres positional-reference semantics, beyond the acceptance tests."""

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_group_by_position_out_of_range(self):
        v = self.srv.sql_validate(
            query="SELECT p.category FROM public.products p GROUP BY 5")
        self.assertFalse(v["ok"])
        self.assertEqual(v["error"]["code"], "parse_error")
        self.assertIn("position 5 is not in select list", v["error"]["message"])

    def test_order_by_2_desc_sorts_by_second_item(self):
        r = exe(self.srv, "SELECT p.category, COUNT(*) AS n FROM public.products p "
                          "GROUP BY p.category ORDER BY 2 DESC")
        counts = [row[1] for row in r["rows"]]
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertEqual(counts, [17, 16, 15, 14, 11, 7])

    def test_group_by_1_matches_group_by_expr(self):
        a = exe(self.srv, "SELECT p.category, COUNT(*) AS n FROM public.products p "
                          "GROUP BY 1 ORDER BY 1")
        b = exe(self.srv, "SELECT p.category, COUNT(*) AS n FROM public.products p "
                          "GROUP BY p.category ORDER BY p.category")
        self.assertEqual(a["rows"], b["rows"])


def row_count_of(r):
    return r["row_count"]


if __name__ == "__main__":
    unittest.main()
