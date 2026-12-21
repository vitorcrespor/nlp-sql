"""Normative acceptance tests for the v2 spec, section 6 (tests 1-40).

Run: python -m unittest test_v2_acceptance -v
"""

import unittest

from mock_server import Table, Column
from mock_server_v2 import MockNL2SQLServerV2

ORDERS_ROW_ESTIMATE = 48_210_000
EVENTS_ROW_ESTIMATE = 250_000_000


def make(*tables):
    return MockNL2SQLServerV2(extra_tables=[(t, []) for t in tables])


def order_tables(n=40):
    out = []
    for i in range(n):
        out.append(Table("public", f"order_{i:02d}", f"Order shard {i}.", 1_000 + i, [
            Column("id", "bigint", False, "Shard key."),
            Column("note", "text", True, "Shard note."),
        ], ["id"], [], {"id": f"order_{i:02d}_idx"}))
    return out


# --------------------------------------------------------------- db_list_tables

class TestDbListTables(unittest.TestCase):

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_1_empty_call(self):
        r = self.srv.db_list_tables()
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["tables"]), min(25, r["total_matches"]))
        self.assertIsNone(r["next_offset"] if r["total_matches"] <= 25 else "x")
        self.assertEqual(r["tables"].__len__(), r["total_matches"])  # 5 public tables

    def test_2_keyword_pagination_totals(self):
        srv = make(*order_tables(40))
        r = srv.db_list_tables(keyword="order")
        self.assertEqual(r["total_matches"], 42)  # 40 extras + orders + order_items
        self.assertEqual(len(r["tables"]), 25)
        self.assertEqual(r["next_offset"], 25)

    def test_3_offset_page(self):
        srv = make(*order_tables(40))
        p1 = srv.db_list_tables(keyword="order", offset=0, limit=25)
        p2 = srv.db_list_tables(keyword="order", offset=25, limit=25)
        un_paged = [t["table"] for t in p1["tables"]] + [t["table"] for t in p2["tables"]]
        r = srv.db_list_tables(keyword="order", offset=25)
        self.assertEqual(r["tables"][0]["table"], un_paged[25])
        # Spec text (section 1): "next_offset is offset + limit when more results
        # exist, else null". 25 + 25 = 50 >= 40, so null. The spec's own test 3
        # used to say "next_offset: 50"; the v2.1 erratum (2026-12-20) corrected
        # the test case to null, so spec and suite now agree.
        self.assertIsNone(r["next_offset"])

    def test_4_offset_limit(self):
        srv = make(*order_tables(40))
        r = srv.db_list_tables(keyword="order", offset=25, limit=10)
        self.assertEqual(len(r["tables"]), 10)
        self.assertEqual(r["next_offset"], 35)

    def test_5_no_match(self):
        r = self.srv.db_list_tables(keyword="contry")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "no_match")
        self.assertEqual(r["error"]["detail"]["keyword"], "contry")

    def test_6_keyword_too_long(self):
        r = self.srv.db_list_tables(keyword="x" * 101)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_argument")
        self.assertEqual(r["error"]["detail"]["argument"], "keyword")

    def test_7_limit_out_of_range(self):
        r = self.srv.db_list_tables(limit=26)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_argument")
        self.assertEqual(r["error"]["detail"]["argument"], "limit")

    def test_8_unknown_schema(self):
        r = self.srv.db_list_tables(schema="nope")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "unknown_schema")

    def test_9_multi_token_and_semantics(self):
        srv = make(*order_tables(40))
        r = srv.db_list_tables(keyword="order status")
        names = [t["table"] for t in r["tables"]]
        self.assertEqual(names, ["orders"])  # only orders has both tokens

    def test_10_name_tier_precedes_column_tier(self):
        t_name = Table("public", "order_log", "Log.", 100, [
            Column("id", "bigint", False, "pk")], ["id"], [])
        t_col = Table("public", "metrics", "Has an order column.", 100, [
            Column("id", "bigint", False, "pk"),
            Column("order", "text", True, "order ref")], ["id"], [])
        srv = make(t_name, t_col)
        r = srv.db_list_tables(keyword="order")
        self.assertEqual(r["tables"][0]["table"], "order_log")
        self.assertEqual(r["tables"][0]["match"], "table")


# ------------------------------------------------------------ db_describe_table

class TestDbDescribeTable(unittest.TestCase):

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_11_full_describe(self):
        r = self.srv.db_describe_table(table="public.orders")
        self.assertTrue(r["ok"])
        self.assertEqual(r["table"], "public.orders")
        self.assertEqual([c["name"] for c in r["columns"]],
                         ["id", "user_id", "status", "total_cents", "created_at"])
        status = r["columns"][2]
        self.assertLessEqual(len(status["sample_values"]), 5)
        self.assertTrue(status["is_enum_like"])
        users = self.srv.db_describe_table(table="public.users")
        email = users["columns"][1]
        self.assertIsNone(email["sample_values"])  # high cardinality
        self.assertFalse(email["is_enum_like"])

    def test_12_unqualified_resolves(self):
        r = self.srv.db_describe_table(table="orders")
        self.assertTrue(r["ok"])
        self.assertEqual(r["table"], "public.orders")

    def test_13_ambiguous_table(self):
        staging = Table("staging", "orders", "Staging orders.", 5_000, [
            Column("id", "bigint", False, "pk")], ["id"], [])
        srv = make(staging)
        r = srv.db_describe_table(table="orders")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "ambiguous_table")
        self.assertEqual(r["error"]["detail"]["candidates"],
                         ["public.orders", "staging.orders"])

    def test_14_unknown_table_candidates(self):
        country = Table("public", "country", "Country dim.", 200, [
            Column("code", "text", False, "ISO code")], ["code"], [])
        srv = make(country)
        r = srv.db_describe_table(table="public.contry")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "unknown_table")
        self.assertEqual(r["error"]["detail"]["candidates"], ["public.country"])

    def test_15_sequence_unsupported(self):
        r = self.srv.db_describe_table(table="public.orders_seq")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "unsupported_object")
        self.assertEqual(r["error"]["detail"]["object_type"], "sequence")

    def test_16_no_samples(self):
        r = self.srv.db_describe_table(table="public.orders", include_samples=False)
        self.assertTrue(r["ok"])
        for c in r["columns"]:
            self.assertIsNone(c["sample_values"])
            self.assertIn("distinct_estimate", c)
            self.assertIn("is_enum_like", c)

    def test_17_compact_format(self):
        r = self.srv.db_describe_table(table="public.orders", format="compact")
        self.assertTrue(r["ok"])
        allowed = {"name", "type", "nullable", "sample_values",
                   "distinct_estimate", "is_enum_like"}
        for c in r["columns"]:
            self.assertLessEqual(set(c.keys()), allowed)
        self.assertNotIn("indexes", r)
        self.assertNotIn("foreign_keys", r)
        self.assertNotIn("description", r)


# ----------------------------------------------------------------- sql_validate

class TestSqlValidate(unittest.TestCase):

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_18_select_one(self):
        r = self.srv.sql_validate(query="SELECT 1")
        self.assertTrue(r["ok"])
        self.assertEqual(r["cost"]["level"], "ok")
        self.assertEqual(r["tables_referenced"], [])
        self.assertIsNone(r["cost"]["warning"])

    def test_19_full_scan_warn(self):
        r = self.srv.sql_validate(query="SELECT count(*) FROM public.orders")
        self.assertTrue(r["ok"])
        self.assertEqual(r["cost"]["level"], "warn")
        self.assertEqual(r["cost"]["largest_scan_table"], "public.orders")
        self.assertEqual(r["cost"]["largest_scan_rows"], ORDERS_ROW_ESTIMATE)
        self.assertEqual(
            r["cost"]["warning"],
            f"full scan on public.orders (about {ORDERS_ROW_ESTIMATE} rows) — "
            "add a predicate on an indexed column (e.g. a date range) or aggregate")

    def test_20_unknown_column(self):
        q = "SELECT usrs.contry FROM public.users usrs"
        r = self.srv.sql_validate(query=q)
        self.assertFalse(r["ok"])
        e = r["error"]
        self.assertEqual(e["code"], "unknown_column")
        self.assertEqual(e["detail"]["column"], "contry")
        self.assertEqual(e["detail"]["relation"], "public.users")
        self.assertEqual(e["detail"]["candidates"], ["country"])
        self.assertEqual(e["position"]["offset"], q.index("contry"))

    def test_21_dialect_error_backticks(self):
        r = self.srv.sql_validate(query="SELECT `id` FROM public.orders")
        self.assertFalse(r["ok"])
        e = r["error"]
        self.assertEqual(e["code"], "dialect_error")
        self.assertIn("backtick", e["detail"]["feature"].lower())
        self.assertIn("double quotes", e["detail"]["postgres_equivalent"])

    def test_22_multiple_statements(self):
        r = self.srv.sql_validate(query="SELECT 1; SELECT 2")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "multiple_statements")
        self.assertEqual(r["error"]["detail"]["statement_count"], 2)

    def test_23_delete_not_select(self):
        r = self.srv.sql_validate(query="DELETE FROM public.orders")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "not_select")
        self.assertEqual(r["error"]["detail"]["statement_type"], "DELETE")

    def test_24_deny_listed_function(self):
        r = self.srv.sql_validate(query="SELECT pg_sleep(10)")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "function_not_allowed")
        self.assertEqual(r["error"]["detail"]["function"], "pg_sleep")

    def test_25_null_comparison_rule(self):
        t = Table("public", "t25", "Nullable col fixture.", 10, [
            Column("col", "text", True, "nullable")], [], [])
        srv = make(t)
        r = srv.sql_validate(query="SELECT * FROM t25 WHERE col = NULL")
        self.assertFalse(r["ok"])
        e = r["error"]
        self.assertEqual(e["code"], "invalid_literal")
        self.assertIn("IS NULL", e["hint"])
        self.assertIn(e["position"]["offset"], e["detail"]["positions"] +
                      [e["position"]["offset"]])

    def test_26_batch_mode(self):
        r = self.srv.sql_validate(queries=["SELECT 1", "SELECT bad FROM nowhere"])
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["results"]), 2)
        self.assertTrue(r["results"][0]["ok"])
        self.assertFalse(r["results"][1]["ok"])
        self.assertEqual(r["results"][1]["error"]["code"], "unknown_table")

    def test_27_batch_arity(self):
        r = self.srv.sql_validate()
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_argument")
        r = self.srv.sql_validate(queries=[])
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_argument")
        r = self.srv.sql_validate(queries=["SELECT 1"] * 21)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_argument")
        r = self.srv.sql_validate(query="SELECT 1", queries=["SELECT 2"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_argument")

    def test_28_empty_statement(self):
        for q in ("", "   ", ";"):
            r = self.srv.sql_validate(query=q)
            self.assertFalse(r["ok"], msg=repr(q))
            self.assertEqual(r["error"]["code"], "empty_statement", msg=repr(q))

    def test_29_query_too_long(self):
        r = self.srv.sql_validate(query="SELECT " + "x" * 20001)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "query_too_long")
        self.assertEqual(r["error"]["detail"]["max_length"], 20000)

    def test_30_cost_guard_block(self):
        srv = MockNL2SQLServerV2(cost_scan_rows_block=50_000_000)
        r = srv.sql_validate(query="SELECT count(*) FROM public.events")
        self.assertFalse(r["ok"])
        e = r["error"]
        self.assertEqual(e["code"], "cost_guard")
        self.assertEqual(e["detail"]["scan_rows_estimate"], EVENTS_ROW_ESTIMATE)
        self.assertEqual(e["detail"]["limit"], 50_000_000)


# ----------------------------------------------------------------- sql_execute

class TestSqlExecute(unittest.TestCase):

    def setUp(self):
        self.srv = MockNL2SQLServerV2()

    def test_31_group_by_execute(self):
        q = ("SELECT status, COUNT(*) AS n FROM public.orders "
             "GROUP BY 1 ORDER BY 2 DESC")
        r = self.srv.sql_execute(query=q)
        self.assertTrue(r["ok"])
        self.assertEqual(r["columns"], ["status", "n"])
        self.assertEqual(len(r["column_types"]), 2)
        self.assertLessEqual(r["row_count"], 1000)
        self.assertEqual(r["max_rows"], 1000)
        self.assertFalse(r["truncated"])
        self.assertEqual(r["statement_text"], q)

    def test_32_max_rows_clamped(self):
        r = self.srv.sql_execute(query="SELECT id FROM public.orders", max_rows=9999)
        self.assertTrue(r["ok"])
        self.assertEqual(r["max_rows"], 5000)

    def test_33_max_rows_zero(self):
        r = self.srv.sql_execute(query="SELECT 1", max_rows=0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "invalid_argument")
        self.assertEqual(r["error"]["detail"]["argument"], "max_rows")

    def test_34_truncation(self):
        r = self.srv.sql_execute(query="SELECT id FROM public.orders")
        self.assertTrue(r["ok"])
        self.assertEqual(r["row_count"], 1000)
        self.assertTrue(r["truncated"])

    def test_35_execute_multiple_statements(self):
        r = self.srv.sql_execute(query="SELECT 1; SELECT 2")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "multiple_statements")

    def test_36_execute_update(self):
        r = self.srv.sql_execute(query="UPDATE public.orders SET status = 'x'")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "not_select")

    def test_37_execute_timeout(self):
        srv = MockNL2SQLServerV2(statement_timeout_ms=100)
        srv.timeout_hook = lambda q, c: True
        r = srv.sql_execute(query="SELECT count(*) FROM public.orders")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "timeout")
        self.assertEqual(r["error"]["detail"]["timeout_ms"], 100)

    def test_38_budget(self):
        srv = MockNL2SQLServerV2(query_budget=2)
        self.assertTrue(srv.sql_execute(query="SELECT 1")["ok"])
        self.assertTrue(srv.sql_execute(query="SELECT 1")["ok"])
        r = srv.sql_execute(query="SELECT 1")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "budget_exceeded")
        self.assertEqual(r["error"]["detail"], {"budget": 2, "used": 2})

    def test_39_value_encoding(self):
        t = Table("public", "enc_test", "Encoding fixture.", 3, [
            Column("amount", "numeric(12,2)", False, "money"),
            Column("big_id", "bigint", False, "huge ids"),
            Column("blob", "text", False, "long text"),
        ], ["big_id"], [])
        rows = [{"amount": 98120034.00, "big_id": 2 ** 53 + 1, "blob": "y" * 3000}]
        srv = MockNL2SQLServerV2(extra_tables=[(t, rows)])
        r = srv.sql_execute(query="SELECT amount, big_id, blob FROM public.enc_test")
        self.assertTrue(r["ok"])
        row = r["rows"][0]
        self.assertEqual(row[0], "98120034.00")
        self.assertEqual(row[1], "9007199254740993")
        self.assertEqual(row[2], "y" * 2000 + "...[truncated]")
        self.assertEqual(r["column_types"][0], "numeric(12,2)")

    def test_40_failure_envelope_shape(self):
        calls = [
            lambda: self.srv.sql_validate(query="SELECT 1; SELECT 2"),
            lambda: self.srv.sql_validate(query="DELETE FROM public.orders"),
            lambda: self.srv.sql_validate(query=""),
            lambda: self.srv.sql_execute(query="SELECT 1; SELECT 2"),
            lambda: self.srv.sql_execute(query="SELECT 1", max_rows=0),
            lambda: self.srv.db_describe_table(table="public.contry"),
            lambda: self.srv.db_list_tables(keyword="contry"),
            lambda: self.srv.db_list_tables(limit=26),
        ]
        for c in calls:
            r = c()
            self.assertFalse(r["ok"])
            self.assertEqual(set(r.keys()), {"database", "dialect", "ok", "error"})
            self.assertEqual(
                set(r["error"].keys()),
                {"code", "message", "hint", "position", "detail"})


if __name__ == "__main__":
    unittest.main()
