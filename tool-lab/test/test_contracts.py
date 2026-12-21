"""Spec-contract tests for the nl2sql tool suite.

Each test asserts something the spec (references/tools.md) states or implies. Where the
spec is silent, the test pins the choice the mock made and carries a `GAP:` tag in its
docstring; the full list is in report.md. Tests tagged `SPEC-BUG` read the spec text
itself and are EXPECTED TO FAIL until the spec is corrected -- they are kept failing on
purpose (fail-closed), never marked expectedFailure.

Run from this directory:  python -m unittest test_contracts -v
"""

import json
import os
import re
import unittest
from collections import Counter
from pathlib import Path

from mock_server import (
    MockNL2SQLServer, Table, Column,
    DATABASE_ID, DIALECT, VALIDATE_ERROR_CODES, EXECUTE_ERROR_CODES,
    STATEMENT_TIMEOUT_S, DEFAULT_MAX_ROWS, MAX_ROWS_CAP, MAX_TABLES,
    SAMPLE_VALUES_LIMIT, LOW_CARDINALITY_MAX_DISTINCT, COST_WARNING_ROWS, COST_GUARD_ROWS,
    TABLE_NOT_FOUND, BUDGET_EXCEEDED,
)

SPEC_PATH = Path(
    os.environ.get("NL2SQL_SPEC")
    or Path.home() / ".catpaw" / "skills" / "nl2sql" / "references" / "tools.md"
)


def _spec_text() -> str:
    return SPEC_PATH.read_text(encoding="utf-8")


def _spec_json_blocks() -> list:
    """Return, per ```json block in the spec, the list of JSON objects it contains.

    The spec bundles `// parameters` and `// returns` examples in one fence per tool, so there
    are five blocks: db_list_tables, db_describe_table, sql_validate, sql_execute, run_sql.
    """
    blocks = []
    for raw in re.findall(r"```json\r?\n(.*?)```", _spec_text(), re.S):
        lines = [ln for ln in raw.splitlines() if not ln.strip().startswith("//")]
        text = "\n".join(lines)
        text = re.sub(r",\s*\.\.\.", "", text)          # spec uses "..." as a placeholder
        text = text.replace("...", "")
        objs, idx, dec = [], 0, json.JSONDecoder()
        while idx < len(text):
            while idx < len(text) and text[idx] in " \r\n\t":
                idx += 1
            if idx >= len(text):
                break
            obj, end = dec.raw_decode(text, idx)
            objs.append(obj)
            idx = end
        blocks.append(objs)
    return blocks


def _spec_block(tool: str) -> list:
    """JSON objects of the spec block whose parameters example mentions `tool`'s parameter set."""
    key = {"db_list_tables": "keyword", "db_describe_table": "table",
           "sql_validate": "query", "sql_execute": "max_rows", "run_sql": "sql"}[tool]
    for objs in _spec_json_blocks():
        if objs and key in objs[0] and (tool != "sql_validate" or "max_rows" not in objs[0]):
            return objs
    raise AssertionError(f"spec block for {tool} not found")


def _spec_enum() -> list:
    m = re.search(r"`(parse_error[^`\n]*)`", _spec_text())
    return re.findall(r"[a-z_]+", m.group(1)) if m else []


class ContractTestCase(unittest.TestCase):
    def setUp(self):
        self.s = MockNL2SQLServer()


# ===================================================================== database identifier

class DatabaseIdentifierContract(ContractTestCase):
    """Intro: all tools 'share the same database identifier in responses'."""

    RESPONSES = [
        ("list", lambda s: s.db_list_tables()),
        ("list_kw", lambda s: s.db_list_tables("orders")),
        ("describe", lambda s: s.db_describe_table("public.orders")),
        ("describe_error", lambda s: s.db_describe_table("public.nope")),
        ("validate_ok", lambda s: s.sql_validate("SELECT 1")),
        ("validate_error", lambda s: s.sql_validate("DELETE FROM orders")),
        ("execute_ok", lambda s: s.sql_execute("SELECT 1")),
        ("execute_error", lambda s: s.sql_execute("DELETE FROM orders")),
        ("execute_timeout", lambda s: s.sql_execute("SELECT pg_sleep(15)")),
    ]

    def test_database_present_in_every_response(self):
        for name, call in self.RESPONSES:
            with self.subTest(response=name):
                resp = call(self.s)
                self.assertIn("database", resp, f"{name} response lacks 'database'")
                self.assertEqual(resp["database"], DATABASE_ID)

    def test_database_is_consistent_and_configurable(self):
        other = MockNL2SQLServer(database_id="staging-replica")
        ids = {call(self.s)["database"] for _, call in self.RESPONSES}
        other_ids = {call(other)["database"] for _, call in self.RESPONSES}
        self.assertEqual(ids, {DATABASE_ID})
        self.assertEqual(other_ids, {"staging-replica"})

    def test_every_response_is_json_serializable(self):
        for name, call in self.RESPONSES:
            with self.subTest(response=name):
                json.dumps(call(self.s))


# ===================================================================== db_list_tables

class ListTablesContract(ContractTestCase):
    def test_happy_path_shape(self):
        resp = self.s.db_list_tables("orders")
        self.assertEqual(set(resp), {"database", "tables"})
        t = resp["tables"][0]
        self.assertEqual((t["schema"], t["table"]), ("public", "orders"))
        self.assertEqual(set(t), {"schema", "table", "columns", "row_estimate", "description"})
        self.assertEqual(t["columns"], ["id", "user_id", "status", "total_cents", "created_at"])
        self.assertIsInstance(t["row_estimate"], int)
        self.assertEqual(t["description"], "One row per order, all statuses.")

    def test_all_five_spec_tables_exist(self):
        names = {t["table"] for t in self.s.db_list_tables()["tables"]}
        self.assertTrue({"users", "orders", "order_items", "products", "events"} <= names, names)

    def test_keyword_matches_table_name(self):
        names = {t["table"] for t in self.s.db_list_tables("products")["tables"]}
        self.assertEqual(names, {"products"})

    def test_keyword_matches_column_name(self):
        names = {t["table"] for t in self.s.db_list_tables("total_cents")["tables"]}
        self.assertEqual(names, {"orders"})

    def test_keyword_matches_description(self):
        names = {t["table"] for t in self.s.db_list_tables("clickstream")["tables"]}
        self.assertEqual(names, {"events"})

    def test_keyword_is_case_insensitive_substring(self):
        # "PROD" also hits order_items.product_id -- the spec says columns are searched too.
        self.assertEqual({t["table"] for t in self.s.db_list_tables("PROD")["tables"]}, {"products", "order_items"})
        self.assertEqual({t["table"] for t in self.s.db_list_tables("TOTAL_CENTS")["tables"]}, {"orders"})
        self.assertEqual({t["table"] for t in self.s.db_list_tables("CLICKSTREAM")["tables"]}, {"events"})
        self.assertEqual({t["table"] for t in self.s.db_list_tables("ord")["tables"]}, {"orders", "order_items"})

    def test_keyword_without_match_returns_empty_list(self):
        resp = self.s.db_list_tables("zzzz_not_a_thing")
        self.assertEqual(resp["tables"], [])
        self.assertEqual(resp["database"], DATABASE_ID)

    def test_relevance_table_name_ranks_above_column_match(self):
        # GAP: relevance formula undefined; mock ranks table-name > column > description.
        names = [t["table"] for t in self.s.db_list_tables("user")["tables"]]
        self.assertEqual(names[0], "users")
        self.assertEqual(set(names), {"users", "orders", "events"})

    def test_omitted_keyword_returns_largest_tables_first(self):
        resp = self.s.db_list_tables()
        est = [t["row_estimate"] for t in resp["tables"]]
        self.assertEqual(est, sorted(est, reverse=True))
        self.assertEqual(resp["tables"][0]["table"], "events")

    def test_keyword_and_omitted_both_cap_at_25(self):
        extra = [Table("public", f"dim_{i:02d}", "dim", 100 + i, [Column("id", "integer", False, "")], ["id"], [])
                 for i in range(30)]
        s = MockNL2SQLServer(extra_tables=[(t, []) for t in extra])
        self.assertEqual(len(s.db_list_tables()["tables"]), MAX_TABLES)
        self.assertEqual(len(s.db_list_tables("dim_")["tables"]), MAX_TABLES)
        self.assertEqual(len(s.db_list_tables("dim_")["tables"]), 25)

    def test_restricted_table_is_hidden(self):
        # GAP: spec silent on tables without SELECT grant; mock hides them (like information_schema).
        names = {t["table"] for t in self.s.db_list_tables()["tables"]}
        self.assertNotIn("admin_audit", names)

    def test_empty_keyword_behaves_like_omitted(self):
        # GAP: spec says "optional" but not what an empty string means.
        self.assertEqual(self.s.db_list_tables("")["tables"], self.s.db_list_tables()["tables"])

    def test_keyword_does_not_search_schema_name(self):
        # GAP: "table" name is matched without the schema qualifier; "public" matches nothing.
        self.assertEqual(self.s.db_list_tables("public")["tables"], [])


# ===================================================================== db_describe_table

class DescribeTableContract(ContractTestCase):
    def test_happy_path_matches_spec_example(self):
        r = self.s.db_describe_table("public.orders")
        self.assertEqual(r["database"], DATABASE_ID)
        self.assertEqual(r["table"], "public.orders")
        self.assertEqual(r["dialect"], "postgres")
        self.assertEqual([c["name"] for c in r["columns"]],
                         ["id", "user_id", "status", "total_cents", "created_at"])
        status = next(c for c in r["columns"] if c["name"] == "status")
        self.assertEqual(status["type"], "text")
        self.assertFalse(status["nullable"])
        self.assertEqual(status["description"], "created|paid|shipped|delivered|cancelled|test")
        self.assertEqual(status["sample_values"], ["delivered", "paid", "shipped", "cancelled", "created"])
        self.assertEqual(r["primary_key"], ["id"])
        self.assertEqual(r["foreign_keys"], [{"columns": ["user_id"], "references": "public.users(id)"}])
        self.assertEqual(sorted(r["indexes"]), ["orders_created_at_idx", "orders_status_idx", "orders_user_id_idx"])

    def test_every_column_has_the_spec_fields(self):
        for table in ("users", "orders", "order_items", "products", "events"):
            with self.subTest(table=table):
                r = self.s.db_describe_table(f"public.{table}")
                self.assertEqual(r["table"], f"public.{table}")
                self.assertEqual(r["dialect"], DIALECT)
                for c in r["columns"]:
                    self.assertEqual(set(c), {"name", "type", "nullable", "description", "sample_values"})
                    self.assertIsInstance(c["nullable"], bool)
                    self.assertIsInstance(c["description"], str)

    def test_accepts_unqualified_table_name(self):
        # GAP: spec shows "public.orders" only; mock defaults the schema to public.
        self.assertEqual(self.s.db_describe_table("orders")["table"], "public.orders")

    def test_sample_values_are_most_frequent_low_cardinality_values(self):
        cols = {c["name"]: c for c in self.s.db_describe_table("public.orders")["columns"]}
        counts = Counter(r["status"] for r in self.s._rows[("public", "orders")])
        self.assertGreater(len(counts), SAMPLE_VALUES_LIMIT)
        expected = [v for v, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:SAMPLE_VALUES_LIMIT]]
        self.assertEqual(cols["status"]["sample_values"], expected)
        self.assertLessEqual(len(cols["status"]["sample_values"]), 5)

    def test_sample_values_null_for_wide_columns(self):
        cols = {c["name"]: c for c in self.s.db_describe_table("public.users")["columns"]}
        self.assertIsNone(cols["email"]["sample_values"])
        self.assertIsNone(cols["created_at"]["sample_values"])
        self.assertIsInstance(cols["country"]["sample_values"], list)
        self.assertEqual(cols["status"]["sample_values"], ["active", "inactive", "suspended"])

    def test_sample_values_threshold_is_the_documented_constant(self):
        # GAP: "low-cardinality" has no number; mock uses LOW_CARDINALITY_MAX_DISTINCT.
        rows = [{"id": i, "lo": i % 5, "hi": i} for i in range(LOW_CARDINALITY_MAX_DISTINCT + 1)]
        t = Table("public", "t", "d", 10, [Column("id", "int", False, ""), Column("lo", "int", False, ""),
                                            Column("hi", "int", False, "")], ["id"], [])
        s = MockNL2SQLServer(extra_tables=[(t, rows)])
        cols = {c["name"]: c for c in s.db_describe_table("public.t")["columns"]}
        self.assertEqual(len(cols["lo"]["sample_values"]), 5)
        self.assertIsNone(cols["hi"]["sample_values"])

    def test_unknown_table_returns_structured_error(self):
        # GAP: spec defines no error shape for db_describe_table; mock uses a not-found code.
        r = self.s.db_describe_table("public.no_such_table")
        self.assertEqual(r["database"], DATABASE_ID)
        self.assertEqual(r["error"]["code"], TABLE_NOT_FOUND)
        self.assertIn("no_such_table", r["error"]["message"])
        self.assertIsInstance(r["error"]["hint"], str)

    def test_restricted_table_is_permission_denied(self):
        r = self.s.db_describe_table("public.admin_audit")
        self.assertEqual(r["error"]["code"], "permission_denied")


# ===================================================================== sql_validate

class ValidateContract(ContractTestCase):
    def test_ok_shape(self):
        r = self.s.sql_validate(
            "SELECT o.status, COUNT(*) AS n FROM orders o JOIN users u ON u.id = o.user_id "
            "WHERE u.country = 'br' GROUP BY o.status")
        self.assertEqual(r["database"], DATABASE_ID)
        self.assertIs(r["ok"], True)
        self.assertEqual(r["tables_referenced"], ["public.orders", "public.users"])
        self.assertEqual(set(r["cost"]), {"rows_scanned_estimate", "warning"})
        self.assertIsInstance(r["cost"]["rows_scanned_estimate"], int)
        self.assertTrue(r["cost"]["warning"] is None or isinstance(r["cost"]["warning"], str))
        self.assertNotIn("error", r)

    def test_unqualified_tables_resolve_to_public(self):
        self.assertEqual(self.s.sql_validate("SELECT * FROM orders")["tables_referenced"], ["public.orders"])

    def test_tables_referenced_are_deduplicated_and_qualified(self):
        r = self.s.sql_validate("SELECT 1 FROM events e JOIN orders o ON o.id = e.id JOIN users u ON u.id = o.user_id JOIN orders o2 ON o2.id = o.id")
        self.assertEqual(r["tables_referenced"], ["public.events", "public.orders", "public.users"])

    def test_no_warning_below_threshold(self):
        r = self.s.sql_validate("SELECT email FROM users WHERE id = 7")
        self.assertLess(r["cost"]["rows_scanned_estimate"], COST_WARNING_ROWS)
        self.assertIsNone(r["cost"]["warning"])

    def test_full_scan_warning_names_table_and_is_advisory(self):
        r = self.s.sql_validate("SELECT COUNT(*) FROM orders")
        self.assertEqual(r["ok"], True)   # advisory, not an error
        self.assertEqual(r["cost"]["warning"],
                         "full scan on orders (48M rows) — add a created_at predicate or aggregate")
        self.assertGreaterEqual(r["cost"]["rows_scanned_estimate"], COST_WARNING_ROWS)

    def test_indexed_predicate_removes_warning(self):
        q = "SELECT id FROM orders WHERE user_id = %d" % self.s._rows[("public", "orders")][0]["user_id"]
        self.assertIsNone(self.s.sql_validate(q)["cost"]["warning"])
        r = self.s.sql_validate("SELECT id FROM orders WHERE created_at >= DATE '2024-06-01'")
        # a range on an indexed column scales the estimate down but a 10 % slice of 48M still warns
        self.assertEqual(r["cost"]["rows_scanned_estimate"], 4_821_000)
        self.assertIn("warning", r["cost"])

    def test_small_table_full_scan_does_not_warn(self):
        r = self.s.sql_validate("SELECT * FROM products")
        self.assertEqual(r["cost"]["rows_scanned_estimate"], 84_000)
        self.assertIsNone(r["cost"]["warning"])

    def test_parse_error_unknown_column_has_hint_and_position(self):
        q = "SELECT u.id, u.contry FROM users u"
        r = self.s.sql_validate(q)
        self.assertEqual(r["database"], DATABASE_ID)
        self.assertIs(r["ok"], False)
        e = r["error"]
        self.assertEqual(e["code"], "parse_error")
        self.assertEqual(e["message"], "column u.contry does not exist")
        self.assertEqual(e["hint"], "did you mean u.country")
        self.assertEqual(e["position"], q.index("contry") + 1)   # GAP: 1-based, points at column token

    def test_parse_error_unknown_table(self):
        e = self.s.sql_validate("SELECT * FROM ordres")["error"]
        self.assertEqual(e["code"], "parse_error")
        self.assertIn("ordres", e["message"])

    def test_parse_error_syntax_error(self):
        for q in ("SELECT id FROM users WHERE (", "SELECT FROM users", "SELECT id FROM users WHERE id = 'unterminated"):
            with self.subTest(q=q):
                e = self.s.sql_validate(q)["error"]
                self.assertEqual(e["code"], "parse_error")
                self.assertIsInstance(e["position"], int)

    def test_parse_error_unknown_function(self):
        e = self.s.sql_validate("SELECT FOO(id) FROM users")["error"]
        self.assertEqual(e["code"], "parse_error")

    def test_parse_error_ambiguous_column(self):
        e = self.s.sql_validate("SELECT id FROM orders o JOIN users u ON u.id = o.user_id")["error"]
        self.assertEqual(e["code"], "parse_error")
        self.assertIn("ambiguous", e["message"])

    def test_not_select(self):
        for q in ("UPDATE orders SET status = 'paid'", "DELETE FROM orders", "INSERT INTO orders VALUES (1)",
                  "DROP TABLE orders", "CREATE TABLE x (i int)", "TRUNCATE orders", "EXPLAIN SELECT 1",
                  "SHOW search_path", "SET statement_timeout = 5", "COPY orders TO STDOUT",
                  "SELECT * INTO new_table FROM orders", "SELECT id FROM orders FOR UPDATE"):
            with self.subTest(q=q):
                e = self.s.sql_validate(q)["error"]
                self.assertEqual(e["code"], "not_select", e)
                self.assertIsInstance(e["message"], str)
                self.assertIsInstance(e["hint"], str)

    def test_multiple_statements(self):
        for q in ("SELECT 1; SELECT 2", "SELECT 1; DROP TABLE orders", "SELECT 1;;SELECT 2",
                  "SELECT 1;\nSELECT 2"):
            with self.subTest(q=q):
                e = self.s.sql_validate(q)["error"]
                self.assertEqual(e["code"], "multiple_statements", e)

    def test_single_trailing_semicolon_is_allowed(self):
        # GAP: spec does not say whether a terminating ';' counts as a second (empty) statement.
        self.assertIs(self.s.sql_validate("SELECT 1;")["ok"], True)
        self.assertIs(self.s.sql_validate("SELECT ';' AS a")["ok"], True)
        self.assertIs(self.s.sql_validate("SELECT 1 -- ; in comment\n")["ok"], True)

    def test_empty_query_is_parse_error(self):
        self.assertEqual(self.s.sql_validate("   ")["error"]["code"], "parse_error")
        self.assertEqual(self.s.sql_validate(";")["error"]["code"], "parse_error")

    def test_permission_denied(self):
        e = self.s.sql_validate("SELECT * FROM admin_audit")["error"]
        self.assertEqual(e["code"], "permission_denied")
        self.assertIn("admin_audit", e["message"])
        e = self.s.sql_validate("SELECT * FROM pg_catalog.pg_shadow")["error"]
        self.assertEqual(e["code"], "permission_denied")

    def test_dialect_error(self):
        cases = {
            "SELECT `id` FROM users": "backtick",
            "SELECT TOP 10 id FROM users": "TOP",
            "SELECT id FROM users LIMIT 10, 20": "LIMIT",
            "SELECT IFNULL(name, '') FROM users": "IFNULL",
            "SELECT DATE_FORMAT(created_at, '%Y') FROM orders": "DATE_FORMAT",
            "SELECT [id] FROM users": "bracket",
        }
        for q, needle in cases.items():
            with self.subTest(q=q):
                e = self.s.sql_validate(q)["error"]
                self.assertEqual(e["code"], "dialect_error", e)
                self.assertIn(needle, e["message"])
                self.assertIsInstance(e["hint"], str)

    def test_postgres_syntax_is_not_a_dialect_error(self):
        for q in ('SELECT "id" FROM users', "SELECT created_at::date FROM orders", "SELECT id FROM users LIMIT 10 OFFSET 5"):
            with self.subTest(q=q):
                self.assertIs(self.s.sql_validate(q)["ok"], True, self.s.sql_validate(q))

    def test_cost_guard(self):
        # GAP: cost_guard is in the enum but the spec never says when it fires (warning is "advisory").
        e = self.s.sql_validate("SELECT * FROM events e, orders o")["error"]
        self.assertEqual(e["code"], "cost_guard")
        self.assertIsInstance(e["hint"], str)

    def test_cte_select_is_accepted(self):
        # GAP: "exactly one SELECT statement" -- mock accepts WITH ... SELECT (read-only, one statement).
        r = self.s.sql_validate("WITH x AS (SELECT id FROM users) SELECT * FROM x")
        self.assertIs(r["ok"], True)
        self.assertEqual(r["tables_referenced"], ["public.users"])

    def test_validate_executes_nothing(self):
        before = self.s.executed_statements
        n_rows = len(self.s._rows[("public", "orders")])
        self.s.sql_validate("SELECT * FROM orders")
        self.s.sql_validate("DELETE FROM orders")
        self.assertEqual(self.s.executed_statements, before)
        self.assertEqual(len(self.s._rows[("public", "orders")]), n_rows)

    def test_error_precedence(self):
        # GAP: spec does not define precedence when several codes apply; mock order is
        # multiple_statements > not_select > dialect_error > parse_error > permission_denied > cost_guard.
        self.assertEqual(self.s.sql_validate("DELETE FROM orders; DROP TABLE orders")["error"]["code"], "multiple_statements")
        self.assertEqual(self.s.sql_validate("SELECT `id` FROM nope")["error"]["code"], "dialect_error")
        self.assertEqual(self.s.sql_validate("SELECT nope FROM admin_audit")["error"]["code"], "permission_denied")


# ===================================================================== sql_execute

class ExecuteContract(ContractTestCase):
    def test_happy_path_shape(self):
        r = self.s.sql_execute("SELECT status, COUNT(*) AS n, SUM(total_cents) AS total_cents "
                               "FROM orders GROUP BY status ORDER BY status", max_rows=4)
        self.assertEqual(r["database"], DATABASE_ID)
        self.assertEqual(r["columns"], ["status", "n", "total_cents"])
        self.assertEqual([row[0] for row in r["rows"]], ["cancelled", "created", "delivered", "paid"])
        self.assertEqual(r["row_count"], 4)
        self.assertIs(r["truncated"], True)
        self.assertIsInstance(r["duration_ms"], int)
        self.assertGreaterEqual(r["duration_ms"], 0)
        self.assertEqual(set(r), {"database", "columns", "rows", "row_count", "truncated", "duration_ms"})

    def test_rows_are_column_aligned_and_json(self):
        r = self.s.sql_execute("SELECT id, email, created_at FROM users ORDER BY id LIMIT 3")
        self.assertEqual(r["columns"], ["id", "email", "created_at"])
        self.assertEqual(len(r["rows"]), 3)
        for row in r["rows"]:
            self.assertEqual(len(row), 3)
        self.assertEqual(r["rows"][0][0], 1)
        self.assertRegex(r["rows"][0][2], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")   # GAP: dates as ISO strings
        json.dumps(r)

    def test_filter_join_order_limit(self):
        r = self.s.sql_execute(
            "SELECT o.id, u.country FROM orders o JOIN users u ON u.id = o.user_id "
            "WHERE o.status = 'paid' AND u.country = 'br' ORDER BY o.total_cents DESC LIMIT 5")
        self.assertEqual(r["row_count"], 5)
        self.assertIs(r["truncated"], False)
        self.assertEqual(r["columns"], ["id", "country"])

    def test_where_operators(self):
        base = self.s.sql_execute("SELECT COUNT(*) FROM orders")["rows"][0][0]
        r = self.s.sql_execute("SELECT COUNT(*) FROM orders WHERE status IN ('paid','shipped') "
                               "AND total_cents BETWEEN 1000 AND 100000 AND id IS NOT NULL "
                               "AND (status LIKE 'pa%' OR status = 'shipped')")["rows"][0][0]
        self.assertGreater(r, 0)
        self.assertLess(r, base)
        n_null = self.s.sql_execute("SELECT COUNT(*) FROM events WHERE user_id IS NULL")["rows"][0][0]
        self.assertGreater(n_null, 0)

    def test_select_without_from(self):
        r = self.s.sql_execute("SELECT 1 AS one, 'x' AS s")
        self.assertEqual(r["rows"], [[1, "x"]])
        self.assertEqual(r["columns"], ["one", "s"])

    def test_default_max_rows_truncates_and_flags(self):
        total = len(self.s._rows[("public", "order_items")])
        self.assertGreater(total, DEFAULT_MAX_ROWS)
        r = self.s.sql_execute("SELECT id FROM order_items")
        self.assertEqual(r["row_count"], DEFAULT_MAX_ROWS)
        self.assertEqual(len(r["rows"]), DEFAULT_MAX_ROWS)
        self.assertIs(r["truncated"], True)

    def test_truncated_false_when_exactly_max_rows_available(self):
        # GAP: "truncates at max_rows" -- mock only flags truncation when MORE than max_rows rows exist.
        n = len(self.s._rows[("public", "orders")])
        r = self.s.sql_execute("SELECT id FROM orders", max_rows=n)
        self.assertEqual(r["row_count"], n)
        self.assertIs(r["truncated"], False)
        r = self.s.sql_execute("SELECT id FROM orders", max_rows=n - 1)
        self.assertEqual(r["row_count"], n - 1)
        self.assertIs(r["truncated"], True)

    def test_row_count_is_rows_returned_not_rows_matched(self):
        # GAP: spec does not say whether row_count counts returned or matching rows.
        r = self.s.sql_execute("SELECT id FROM orders", max_rows=7)
        self.assertEqual((r["row_count"], len(r["rows"]), r["truncated"]), (7, 7, True))

    def test_max_rows_clamped_to_cap(self):
        total = len(self.s._rows[("public", "order_items")])
        self.assertGreater(total, MAX_ROWS_CAP)
        r = self.s.sql_execute("SELECT id FROM order_items", max_rows=10 ** 9)
        self.assertEqual(r["row_count"], MAX_ROWS_CAP)
        self.assertIs(r["truncated"], True)

    def test_max_rows_invalid_values_rejected(self):
        # GAP: spec gives no behaviour for max_rows < 1 or non-integers; mock raises (MCP param validation).
        for bad in (0, -1, "10", 2.5, True):
            with self.subTest(max_rows=bad):
                with self.assertRaises(ValueError):
                    self.s.sql_execute("SELECT 1", max_rows=bad)

    def test_query_limit_below_max_rows_is_not_truncated(self):
        r = self.s.sql_execute("SELECT id FROM order_items LIMIT 10")
        self.assertEqual((r["row_count"], r["truncated"]), (10, False))

    def test_execute_rejects_non_select(self):
        for q in ("UPDATE orders SET status = 'x'", "DROP TABLE orders", "SELECT * INTO t FROM orders"):
            with self.subTest(q=q):
                r = self.s.sql_execute(q)
                self.assertEqual(r["error"]["code"], "not_select")
                self.assertNotIn("rows", r)
                self.assertEqual(r["database"], DATABASE_ID)

    def test_execute_rejects_multiple_statements(self):
        r = self.s.sql_execute("SELECT 1; SELECT 2")
        self.assertEqual(r["error"]["code"], "multiple_statements")

    def test_execute_error_never_exposes_raw_driver_text(self):
        r = self.s.sql_execute("SELECT contry FROM users")
        e = r["error"]
        self.assertEqual(sorted(e), ["code", "hint", "message", "position"])
        self.assertEqual(e["code"], "parse_error")
        self.assertEqual(e["message"], "column contry does not exist")
        self.assertEqual(e["hint"], "did you mean country")
        self.assertIsInstance(e["position"], int)

    def test_timeout(self):
        r = self.s.sql_execute("SELECT pg_sleep(15)")
        e = r["error"]
        self.assertEqual(e["code"], "timeout")
        self.assertEqual(e["message"], f"statement exceeded {STATEMENT_TIMEOUT_S}s server-side limit")
        self.assertEqual(e["hint"], "narrow the time window or aggregate")
        self.assertEqual(r["database"], DATABASE_ID)
        self.assertIs(self.s.sql_execute("SELECT pg_sleep(2)")["truncated"], False)

    def test_timeout_hook_is_replaceable(self):
        self.s.timeout_hook = lambda query, cost: True
        self.assertEqual(self.s.sql_execute("SELECT 1")["error"]["code"], "timeout")
        self.s.timeout_hook = lambda query, cost: False
        self.assertNotIn("error", self.s.sql_execute("SELECT 1"))

    def test_execute_returns_same_codes_as_validate(self):
        bad = {
            "SELECT contry FROM users": "parse_error",
            "SELECT * FROM admin_audit": "permission_denied",
            "SELECT `id` FROM users": "dialect_error",
            "SELECT * FROM events e, orders o": "cost_guard",
            "DELETE FROM orders": "not_select",
            "SELECT 1; SELECT 2": "multiple_statements",
        }
        for q, code in bad.items():
            with self.subTest(q=q):
                self.assertEqual(self.s.sql_validate(q)["error"]["code"], code)
                self.assertEqual(self.s.sql_execute(q)["error"]["code"], code)

    def test_cte_executes(self):
        r = self.s.sql_execute("WITH paid AS (SELECT * FROM orders WHERE status = 'paid') "
                               "SELECT COUNT(*) AS n, SUM(total_cents) AS total FROM paid")
        expected = sum(1 for o in self.s._rows[("public", "orders")] if o["status"] == "paid")
        self.assertEqual(r["columns"], ["n", "total"])
        self.assertEqual(r["rows"][0][0], expected)

    def test_shared_guard_validation_never_passes_what_execute_rejects(self):
        # Implementation note: "validation cannot pass what execution would reject".
        queries = ["SELECT 1", "SELECT * FROM orders", "SELECT nope FROM orders", "SELECT 1; SELECT 2",
                   "GRANT ALL ON orders TO public", "SELECT * FROM pg_catalog.pg_authid",
                   "SELECT LEN(name) FROM users", "SELECT * FROM events, orders, order_items"]
        for q in queries:
            with self.subTest(q=q):
                v = self.s.sql_validate(q)
                x = self.s.sql_execute(q)
                self.assertEqual(v["ok"], "error" not in x, (v, x))
                if not v["ok"]:
                    self.assertEqual(v["error"]["code"], x["error"]["code"])

    def test_query_budget(self):
        # GAP: the optional per-conversation budget has no error code in the spec's enum.
        self.s.query_budget = 2
        self.s.sql_validate("SELECT 1")              # validation is free
        self.assertNotIn("error", self.s.sql_execute("SELECT 1"))
        self.assertNotIn("error", self.s.sql_execute("SELECT 2"))
        r = self.s.sql_execute("SELECT 3")
        self.assertEqual(r["error"]["code"], BUDGET_EXCEEDED)
        self.assertEqual(r["database"], DATABASE_ID)

    def test_every_enum_code_is_included_in_execute_codes(self):
        self.assertEqual(set(VALIDATE_ERROR_CODES) | {"timeout"}, set(EXECUTE_ERROR_CODES))


# ===================================================================== enum completeness

class ErrorCodeEnumContract(ContractTestCase):
    """Every code in the spec enum must actually be produced by sql_validate AND sql_execute."""

    TRIGGERS = {
        "parse_error": "SELECT contry FROM users",
        "not_select": "DELETE FROM orders",
        "multiple_statements": "SELECT 1; SELECT 2",
        "permission_denied": "SELECT * FROM admin_audit",
        "dialect_error": "SELECT `id` FROM users",
        "cost_guard": "SELECT * FROM events e, orders o",
        "timeout": "SELECT pg_sleep(15)",
    }

    def test_mock_enum_matches_spec_text(self):
        self.assertEqual(_spec_enum(), list(VALIDATE_ERROR_CODES))

    def test_every_validate_code_triggers_in_validate(self):
        produced = set()
        for code, q in self.TRIGGERS.items():
            if code not in VALIDATE_ERROR_CODES:
                continue                     # timeout can only come from sql_execute
            with self.subTest(code=code):
                r = self.s.sql_validate(q)
                self.assertIs(r["ok"], False)
                self.assertEqual(r["error"]["code"], code, r)
                produced.add(r["error"]["code"])
                self.assertIn(r["error"]["code"], VALIDATE_ERROR_CODES)
        self.assertEqual(produced, set(VALIDATE_ERROR_CODES))

    def test_timeout_is_not_a_validate_code(self):
        # Documents the spec bug: `timeout` appears in sql_execute's example but not in the enum.
        self.assertNotIn("timeout", VALIDATE_ERROR_CODES)
        self.assertIn("timeout", EXECUTE_ERROR_CODES)

    def test_every_execute_code_triggers_in_execute(self):
        for code, q in self.TRIGGERS.items():
            with self.subTest(code=code):
                r = self.s.sql_execute(q)
                self.assertEqual(r["error"]["code"], code, r)
                self.assertIn(code, EXECUTE_ERROR_CODES)
                self.assertEqual(r["database"], DATABASE_ID)


# ===================================================================== spec-literal tests (SPEC BUGS)

class SpecLiteralContract(unittest.TestCase):
    """These read the spec document itself. They FAIL today because the spec contradicts itself."""

    def test_spec_execute_examples_carry_database_identifier(self):
        """SPEC-BUG: intro promises a shared database identifier in every response, but both
        sql_execute examples (success and error) omit `database`."""
        objs = _spec_block("sql_execute")
        self.assertEqual(len(objs), 3)
        params, success, error = objs
        self.assertEqual(set(params), {"query", "max_rows"})
        for name, obj in (("success", success), ("error", error)):
            with self.subTest(example=name):
                self.assertIn("database", obj, f"sql_execute {name} example lacks 'database'")

    def test_spec_timeout_code_is_in_the_fixed_enum(self):
        """SPEC-BUG: sql_execute's example error uses code `timeout`, which the 'fixed enum' for
        error codes does not list."""
        enum = _spec_enum()
        self.assertEqual(enum, list(VALIDATE_ERROR_CODES))
        execute_codes = {obj["error"]["code"] for obj in _spec_block("sql_execute") if "error" in obj}
        self.assertTrue({"timeout"} <= execute_codes)
        for code in execute_codes:
            with self.subTest(code=code):
                self.assertIn(code, enum)

    def test_spec_error_examples_are_structured(self):
        """Control: every error example in the spec is {code, message[, hint, position]} -- this passes."""
        for objs in (_spec_block("sql_validate"), _spec_block("sql_execute")):
            for obj in objs:
                if "error" in obj:
                    self.assertEqual(obj["error"]["code"], obj["error"]["code"].lower())
                    self.assertIsInstance(obj["error"]["message"], str)
                    self.assertNotIn("Traceback", obj["error"]["message"])


if __name__ == "__main__":
    unittest.main()
