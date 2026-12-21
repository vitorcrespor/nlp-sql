"""Hard-case stress suite (2026-12-20, pre-commit gate).

Harder than test_v2_acceptance (spec section 6) and test_e2e_regression
(replaying the writers' queries). Three flavors:

  A. Hard SQL semantics with *oracles* — every query is checked either against
     a semantically equivalent second form (cross-form equivalence) or against
     an invariant computed independently from other returned rows.
  B. Adversarial contract cases — dialect traps, gate ordering, envelope
     shape, budgets, batch edges, normalization, determinism.
  C. New engine capabilities exercised under load — CASE WHEN (the spec's own
     recommended postgres_equivalent for MySQL IF()), nested, aggregated.

Run: python -m unittest test_hard_cases -v  (from tool-lab/test)
"""

import unittest

from mock_server_v2 import MockNL2SQLServerV2


def exe(srv, q, **kw):
    r = srv.sql_execute(query=q, **kw)
    assert r["ok"], f"query failed: {q!r} -> {r['error']}"
    return r


class TestHardSemantics(unittest.TestCase):
    """A. Hard queries, judged by cross-form equivalence or invariants."""

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_a01_three_table_join_count_distinct(self):
        q1 = ("SELECT COUNT(DISTINCT o.user_id) AS n FROM public.orders o "
              "JOIN public.order_items oi ON oi.order_id = o.id "
              "JOIN public.products p ON p.id = oi.product_id "
              "WHERE p.category = 'food'")
        r1 = exe(self.srv, q1)
        # oracle: same count via events-free second form, EXISTS-style not
        # supported, so assert the partition invariant instead: distinct food
        # buyers <= distinct buyers of anything <= total users
        r_all = exe(self.srv, "SELECT COUNT(DISTINCT user_id) AS n FROM public.orders")
        r_users = exe(self.srv, "SELECT COUNT(*) AS n FROM public.users")
        self.assertLessEqual(r1["rows"][0][0], r_all["rows"][0][0])
        self.assertLessEqual(r_all["rows"][0][0], r_users["rows"][0][0])

    def test_a02_left_join_anti_join_partition(self):
        no_orders = exe(self.srv, "SELECT COUNT(*) AS n FROM public.users u "
                                  "LEFT JOIN public.orders o ON o.user_id = u.id "
                                  "WHERE o.id IS NULL")["rows"][0][0]
        with_orders = exe(self.srv, "SELECT COUNT(DISTINCT user_id) AS n "
                                    "FROM public.orders")["rows"][0][0]
        total = exe(self.srv, "SELECT COUNT(*) AS n FROM public.users")["rows"][0][0]
        self.assertEqual(no_orders + with_orders, total)  # 3 + 497 = 500

    def test_a03_status_partition_invariant(self):
        r = exe(self.srv, "SELECT status, COUNT(*) AS n FROM public.orders "
                          "GROUP BY status")
        total = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders")["rows"][0][0]
        self.assertEqual(sum(row[1] for row in r["rows"]), total)
        self.assertEqual(len(r["rows"]), 6)  # 6 documented statuses

    def test_a04_having_matches_python_filter(self):
        r = exe(self.srv, "SELECT p.category, COUNT(*) AS n FROM public.products p "
                          "GROUP BY p.category HAVING COUNT(*) > 10 ORDER BY n DESC")
        full = exe(self.srv, "SELECT p.category, COUNT(*) AS n FROM public.products p "
                             "GROUP BY p.category")
        expected = sorted(((row[0], row[1]) for row in full["rows"] if row[1] > 10),
                          key=lambda t: -t[1])
        self.assertEqual([tuple(row) for row in r["rows"]], expected)

    def test_a05_between_equals_explicit_range(self):
        q_between = ("SELECT COUNT(*) AS n FROM public.orders "
                     "WHERE created_at BETWEEN DATE '2023-05-01' AND DATE '2023-05-31' "
                     "AND status NOT IN ('cancelled','test')")
        q_range = ("SELECT COUNT(*) AS n FROM public.orders "
                   "WHERE created_at >= DATE '2023-05-01' AND created_at <= DATE '2023-05-31' "
                   "AND status NOT IN ('cancelled','test')")
        self.assertEqual(exe(self.srv, q_between)["rows"], exe(self.srv, q_range)["rows"])

    def test_a06_group_forms_equivalent(self):
        where = "WHERE created_at >= DATE '2023-06-09' AND created_at < DATE '2023-06-16'"
        r_alias = exe(self.srv, f"SELECT created_at::date AS d, COUNT(*) AS n "
                                f"FROM public.users {where} GROUP BY d ORDER BY d")
        r_expr = exe(self.srv, f"SELECT created_at::date AS d, COUNT(*) AS n "
                               f"FROM public.users {where} "
                               f"GROUP BY created_at::date ORDER BY d")
        r_pos = exe(self.srv, f"SELECT created_at::date AS d, COUNT(*) AS n "
                              f"FROM public.users {where} GROUP BY 1 ORDER BY 1")
        self.assertEqual(r_alias["rows"], r_expr["rows"])
        self.assertEqual(r_expr["rows"], r_pos["rows"])
        self.assertEqual([row[1] for row in r_pos["rows"]], [5, 2, 1, 1, 1, 3, 2])

    def test_a07_in_list_equals_or(self):
        r_in = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders "
                             "WHERE status IN ('paid','shipped')")
        r_or = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders "
                             "WHERE status = 'paid' OR status = 'shipped'")
        self.assertEqual(r_in["rows"], r_or["rows"])

    def test_a08_sum_case_equals_filtered_count(self):
        r_sum = exe(self.srv, "SELECT SUM(CASE WHEN status = 'paid' THEN 1 ELSE 0 END) "
                              "AS paid FROM public.orders")
        r_cnt = exe(self.srv, "SELECT COUNT(*) AS paid FROM public.orders "
                              "WHERE status = 'paid'")
        # SUM returns numeric, encoded as a string per the value-encoding rule
        self.assertEqual(float(r_sum["rows"][0][0]), float(r_cnt["rows"][0][0]))

    def test_a09_order_by_negated_expr_equals_desc(self):
        q_neg = ("SELECT id, total_cents FROM public.orders "
                 "ORDER BY total_cents * -1 LIMIT 5")
        q_desc = ("SELECT id, total_cents FROM public.orders "
                  "ORDER BY total_cents DESC LIMIT 5")
        self.assertEqual([row[0] for row in exe(self.srv, q_neg)["rows"]],
                         [row[0] for row in exe(self.srv, q_desc)["rows"]])

    def test_a10_pagination_reassembles(self):
        p1 = exe(self.srv, "SELECT id FROM public.events ORDER BY id LIMIT 50")
        p2 = exe(self.srv, "SELECT id FROM public.events ORDER BY id LIMIT 50 OFFSET 50")
        whole = exe(self.srv, "SELECT id FROM public.events ORDER BY id LIMIT 100")
        self.assertEqual([row[0] for row in p1["rows"]] +
                         [row[0] for row in p2["rows"]],
                         [row[0] for row in whole["rows"]])

    def test_a11_cte_equals_inline(self):
        r_cte = exe(self.srv, "WITH t AS (SELECT id FROM public.products) "
                              "SELECT COUNT(*) FROM t")
        r_inline = exe(self.srv, "SELECT COUNT(*) FROM public.products")
        self.assertEqual(r_cte["rows"], r_inline["rows"])

    def test_a12_count_col_vs_star_null_semantics(self):
        star = exe(self.srv, "SELECT COUNT(*) AS n FROM public.events")["rows"][0][0]
        col = exe(self.srv, "SELECT COUNT(user_id) AS n FROM public.events")["rows"][0][0]
        nulls = exe(self.srv, "SELECT COUNT(*) AS n FROM public.events "
                              "WHERE user_id IS NULL")["rows"][0][0]
        self.assertEqual(star, col + nulls)

    def test_a13_aggregate_ordering_invariant(self):
        r = exe(self.srv, "SELECT MIN(total_cents) AS lo, AVG(total_cents) AS av, "
                          "MAX(total_cents) AS hi FROM public.orders")
        lo, av, hi = (float(v) for v in r["rows"][0])  # numerics arrive as strings
        self.assertLessEqual(lo, av)
        self.assertLessEqual(av, hi)

    def test_a14_empty_result_is_an_answer(self):
        r = exe(self.srv, "SELECT COUNT(*) AS n FROM public.users "
                          "WHERE email LIKE '%@no-such-domain.invalid'")
        self.assertEqual(r["row_count"], 1)
        self.assertEqual(r["rows"], [[0]])
        self.assertFalse(r["truncated"])
        r2 = exe(self.srv, "SELECT id FROM public.users "
                           "WHERE email LIKE '%@no-such-domain.invalid'")
        self.assertEqual(r2["row_count"], 0)
        self.assertEqual(r2["rows"], [])
        self.assertFalse(r2["truncated"])

    def test_a15_limit_zero_and_offset_beyond(self):
        r = exe(self.srv, "SELECT id FROM public.products ORDER BY id LIMIT 0")
        self.assertEqual(r["row_count"], 0)
        self.assertFalse(r["truncated"])
        r2 = exe(self.srv, "SELECT id FROM public.products ORDER BY id OFFSET 1000")
        self.assertEqual(r2["row_count"], 0)

    def test_a16_group_expr_not_in_select(self):
        r = exe(self.srv, "SELECT COUNT(*) AS n FROM public.events "
                          "GROUP BY event_type ORDER BY n DESC LIMIT 3")
        full = exe(self.srv, "SELECT event_type, COUNT(*) AS n FROM public.events "
                             "GROUP BY event_type")
        expected = sorted((row[1] for row in full["rows"]), reverse=True)[:3]
        self.assertEqual([row[0] for row in r["rows"]], expected)

    def test_a17_coalesce_nullif_chain(self):
        r = exe(self.srv, "SELECT COALESCE(NULLIF(status, 'test'), '?') AS s, "
                          "COUNT(*) AS n FROM public.orders GROUP BY 1 "
                          "ORDER BY n DESC LIMIT 1")
        full = exe(self.srv, "SELECT status, COUNT(*) AS n FROM public.orders "
                             "GROUP BY status")
        top = max(full["rows"], key=lambda row: row[1])
        self.assertEqual(r["rows"][0][1], top[1])


class TestAdversarialContract(unittest.TestCase):
    """B. Hard inputs against the v2 contract."""

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def _fail(self, q, code, via=None):
        method = via or self.srv.sql_execute
        r = method(query=q)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], code)
        self.assertEqual(set(r.keys()), {"database", "dialect", "ok", "error"})
        return r["error"]

    def test_b01_dialect_traps(self):
        for q, code in [
            ("SELECT `id` FROM public.products", "dialect_error"),
            ("SELECT TOP 3 id FROM public.products", "dialect_error"),
            ("SELECT id FROM public.products LIMIT 3, 5", "dialect_error"),
            ("SELECT IFNULL(page, 'x') FROM public.events LIMIT 1", "dialect_error"),
        ]:
            err = self._fail(q, code)
            self.assertIn("postgres_equivalent", err["detail"])

    def test_b02_dialect_repair_output_actually_runs(self):
        # the spec's recommended postgres_equivalent for each dialect trap
        for repaired in [
            'SELECT "id" FROM public.products LIMIT 3',
            "SELECT COALESCE(page, 'x') FROM public.events LIMIT 1",
            "SELECT id FROM public.products LIMIT 5 OFFSET 3",
        ]:
            r = self.srv.sql_execute(query=repaired)
            self.assertTrue(r["ok"], repaired)

    def test_b03_gate_order_nested_deny_function(self):
        err = self._fail("SELECT count(*) FROM public.orders WHERE status = 'paid' "
                         "OR pg_sleep(0.1) IS NULL", "function_not_allowed")
        self.assertEqual(err["detail"].get("function"), "pg_sleep")

    def test_b04_data_modifying_cte_rejected(self):
        self._fail("WITH d AS (DELETE FROM public.orders RETURNING id) "
                   "SELECT COUNT(*) FROM d", "not_select")

    def test_b05_write_on_both_tools(self):
        q = "UPDATE public.orders SET status = 'x'"
        self._fail(q, "not_select", via=self.srv.sql_validate)
        self._fail(q, "not_select")

    def test_b06_multiple_statements_both_tools(self):
        q = "SELECT 1; SELECT 2"
        self._fail(q, "multiple_statements", via=self.srv.sql_validate)
        self._fail(q, "multiple_statements")

    def test_b07_static_null_rule_validate_only(self):
        v = self.srv.sql_validate(query="SELECT COUNT(*) FROM public.users "
                                        "WHERE name = NULL")
        self.assertFalse(v["ok"])
        self.assertEqual(v["error"]["code"], "invalid_literal")
        self.assertIsNotNone(v["error"]["position"])
        # execute is not linter-bound: it runs and returns an empty result
        x = self.srv.sql_execute(query="SELECT COUNT(*) FROM public.users "
                                       "WHERE name = NULL")
        self.assertTrue(x["ok"])
        self.assertEqual(x["rows"], [[0]])

    def test_b08_ambiguous_column_carries_positions(self):
        err = self._fail("SELECT id FROM public.orders o "
                         "JOIN public.order_items oi ON oi.order_id = o.id",
                         "ambiguous_column")
        self.assertIn("positions", err["detail"] or {})

    def test_b09_near_miss_column_offers_candidate(self):
        err = self._fail("SELECT stat FROM public.orders LIMIT 1", "unknown_column")
        cands = [c for c in (err["detail"] or {}).get("candidates", [])]
        flat = " ".join(str(c) for c in cands)
        self.assertIn("status", flat)

    def test_b10_normalization_statement_text(self):
        r = exe(self.srv, "SELECT COUNT(*) FROM public.products;")
        self.assertFalse(r["statement_text"].rstrip().endswith(";"))
        r2 = exe(self.srv, "SeLeCt   CoUnT(*)\n FrOm public.products")
        self.assertEqual(r["rows"], r2["rows"])

    def test_b11_budget_guard(self):
        srv = MockNL2SQLServerV2(query_budget=2)
        self.assertTrue(srv.sql_execute(query="SELECT 1")["ok"])
        self.assertTrue(srv.sql_execute(query="SELECT 1")["ok"])
        r = srv.sql_execute(query="SELECT 1")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "budget_exceeded")
        self.assertEqual(r["error"]["detail"]["used"], 2)

    def test_b12_batch_edges(self):
        queries = [f"SELECT {i}" for i in range(20)]
        r = self.srv.sql_validate(queries=queries)
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["results"]), 20)
        # 21 exceeds the cap
        r2 = self.srv.sql_validate(queries=queries + ["SELECT 21"])
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "invalid_argument")

    def test_b13_batch_mixed_verdicts(self):
        r = self.srv.sql_validate(queries=[
            "SELECT COUNT(*) FROM public.orders",
            "SELECT nocol FROM public.orders",
            "SELECT pg_sleep(1)",
        ])
        self.assertTrue(r["ok"])
        codes = [item["error"]["code"] if not item["ok"] else "ok"
                 for item in r["results"]]
        self.assertEqual(codes, ["ok", "unknown_column", "function_not_allowed"])

    def test_b14_max_rows_clamp_and_truncation_boundary(self):
        self.assertEqual(exe(self.srv, "SELECT id FROM public.products",
                             max_rows=9999)["max_rows"], 5000)
        r = self.srv.sql_execute(query="SELECT id FROM public.products", max_rows=0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_argument")
        # exactly-80 rows: boundary is inclusive (truncated false at == cap)
        r80 = exe(self.srv, "SELECT id FROM public.products", max_rows=80)
        self.assertEqual(r80["row_count"], 80)
        self.assertFalse(r80["truncated"])
        r79 = exe(self.srv, "SELECT id FROM public.products", max_rows=79)
        self.assertEqual(r79["row_count"], 79)
        self.assertTrue(r79["truncated"])

    def test_b15_validate_execute_gate_consistency(self):
        # everything validate rejects (shared gates), execute rejects with the
        # same code — safety cannot diverge between the two tools
        for q in [
            "SELECT `id` FROM public.products",
            "SELECT TOP 3 id FROM public.products",
            "SELECT 1; SELECT 2",
            "UPDATE public.orders SET status = 'x'",
            "WITH d AS (DELETE FROM public.orders RETURNING id) SELECT * FROM d",
            "SELECT pg_sleep(1)",
            "SELECT nocol FROM public.orders",
            "SELECT * FROM public.nosuchtable",
        ]:
            v = self.srv.sql_validate(query=q)
            x = self.srv.sql_execute(query=q)
            self.assertFalse(v["ok"], q)
            self.assertFalse(x["ok"], q)
            self.assertEqual(v["error"]["code"], x["error"]["code"], q)

    def test_b16_determinism_across_server_rebuilds(self):
        q = ("SELECT p.category, SUM(oi.quantity * oi.unit_price_cents) AS rev "
             "FROM public.order_items oi "
             "JOIN public.products p ON p.id = oi.product_id "
             "GROUP BY 1 ORDER BY rev DESC LIMIT 5")
        a = exe(MockNL2SQLServerV2(), q)["rows"]
        b = exe(MockNL2SQLServerV2(), q)["rows"]
        self.assertEqual(a, b)

    def test_b17_restricted_table_permission(self):
        err = self._fail("SELECT COUNT(*) FROM public.admin_audit", "permission_denied")
        self.assertIn("hint", err)

    def test_b18_cross_schema_reference(self):
        self._fail("SELECT 1 FROM pg_catalog.pg_tables", "permission_denied")


class TestCaseExpressions(unittest.TestCase):
    """C. CASE WHEN under load — the spec's recommended repair target."""

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_c01_bucket_partition(self):
        r = exe(self.srv, "SELECT CASE WHEN status = 'paid' THEN 1 ELSE 0 END AS flag, "
                          "COUNT(*) AS n FROM public.orders GROUP BY 1 ORDER BY 1")
        total = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders")["rows"][0][0]
        self.assertEqual(sum(row[1] for row in r["rows"]), total)

    def test_c02_multi_branch_ordered_match(self):
        r = exe(self.srv, "SELECT CASE WHEN status IN ('paid','delivered') THEN 'good' "
                          "WHEN status = 'test' THEN 'bad' ELSE 'meh' END AS bucket, "
                          "COUNT(*) AS n FROM public.orders GROUP BY 1 ORDER BY 2 DESC")
        buckets = {row[0]: row[1] for row in r["rows"]}
        paid = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders "
                             "WHERE status IN ('paid','delivered')")["rows"][0][0]
        test = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders "
                             "WHERE status = 'test'")["rows"][0][0]
        self.assertEqual(buckets["good"], paid)
        self.assertEqual(buckets["bad"], test)

    def test_c03_no_else_yields_null(self):
        r = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders "
                          "WHERE CASE WHEN status = 'cancelled' THEN true END")
        cancelled = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders "
                                  "WHERE status = 'cancelled'")["rows"][0][0]
        self.assertEqual(r["rows"][0][0], cancelled)

    def test_c04_nested_case_and_group_by_2(self):
        r = exe(self.srv, "SELECT o.status, "
                          "CASE WHEN CASE WHEN o.status = 'paid' THEN 1 ELSE 0 END = 1 "
                          "THEN 'yes' ELSE 'no' END AS paid_flag, COUNT(*) AS n "
                          "FROM public.orders o GROUP BY 1, 2 ORDER BY 1")
        rows = {tuple(row[:2]): row[2] for row in r["rows"]}
        paid = exe(self.srv, "SELECT COUNT(*) AS n FROM public.orders "
                             "WHERE status = 'paid'")["rows"][0][0]
        self.assertEqual(rows[("paid", "yes")], paid)

    def test_c05_case_column_type_and_name(self):
        r = exe(self.srv, "SELECT CASE WHEN status = 'paid' THEN 1 ELSE 0 END "
                          "FROM public.orders LIMIT 1")
        self.assertEqual(r["column_types"][0], "integer")
        r2 = exe(self.srv, "SELECT CASE WHEN status = 'paid' THEN 'y' END "
                           "FROM public.orders LIMIT 1")
        self.assertEqual(r2["columns"][0], "case")
        self.assertEqual(r2["column_types"][0], "text")

    def test_c06_case_in_aggregate_in_having(self):
        r = exe(self.srv, "SELECT o.user_id, SUM(CASE WHEN o.status = 'paid' "
                          "THEN 1 ELSE 0 END) AS paid_orders FROM public.orders o "
                          "GROUP BY 1 HAVING SUM(CASE WHEN o.status = 'paid' "
                          "THEN 1 ELSE 0 END) > 5 ORDER BY paid_orders DESC LIMIT 3")
        full = exe(self.srv, "SELECT o.user_id, SUM(CASE WHEN o.status = 'paid' "
                             "THEN 1 ELSE 0 END) AS paid_orders FROM public.orders o "
                             "GROUP BY 1")
        expected = sorted((float(row[1]) for row in full["rows"] if float(row[1]) > 5),
                          reverse=True)[:3]
        self.assertEqual([float(row[1]) for row in r["rows"]], expected)


if __name__ == "__main__":
    unittest.main()
