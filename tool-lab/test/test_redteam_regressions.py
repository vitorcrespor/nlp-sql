"""Regression tests for the red-team findings fixed 2026-12-20.

Covers every P0/H fixed after the three expert red-team reports:
- redteam-fuzz.md    P0-1..P0-6 (crash/hang/escape class)
- redteam-contract.md P0-1..P0-7 (contract drift class)
- redteam-semantics.md H1..H11 (wrong-data class)

Each test names the finding it pins. The suite is oracle-free: expectations
were verified against PostgreSQL semantics by the semantics expert and in the
fix probe run.
"""

import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mock_server_v2 import MockNL2SQLServerV2


def _srv():
    return MockNL2SQLServerV2()


class TestCrashAndHang(unittest.TestCase):
    """Fuzz P0 class: no tool call may crash, hang, or skip the envelope."""

    def test_fuzz_p0_1_type_modifier_loop(self):
        s = _srv()
        for q in ("SELECT CAST(1 AS int(", "SELECT CAST('a' AS varchar(10",
                  "SELECT CAST(1 AS numeric(10,2", "SELECT 1::text("):
            r = s.sql_execute(query=q)
            self.assertFalse(r["ok"], q)
            self.assertEqual(r["error"]["code"], "parse_error", q)
            rv = s.sql_validate(query=q)
            self.assertEqual(rv["error"]["code"], "parse_error", q)

    def test_fuzz_p0_2_like_is_linear_time(self):
        s = _srv()
        q = "SELECT '" + "a" * 40 + "' LIKE '" + "%a" * 30 + "%'"
        t0 = time.perf_counter()
        r = s.sql_execute(query=q)
        self.assertLess(time.perf_counter() - t0, 5.0)
        self.assertTrue(r["ok"])
        self.assertIs(r["rows"][0][0], True)  # 40 a's match 30 wildcard groups

    def test_fuzz_p0_3_recursion_depth_returns_envelope(self):
        s = _srv()
        deep = "SELECT " + "(" * 100 + "1" + ")" * 100
        for call in (s.sql_validate, s.sql_execute):
            r = call(query=deep)
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "parse_error")
            self.assertIn("nested", r["error"]["message"])

    def test_fuzz_p0_4_exec_phase_sqlerror_enveloped(self):
        s = _srv()
        for q in ("SELECT 1 LIMIT 'a'", "SELECT 1 LIMIT -1", "SELECT id OFFSET -1",
                  "SELECT 'a'::int", "SELECT CAST('12.5' AS int) * CAST('x' AS int)",
                  "SELECT id, COUNT(*) FROM public.users WHERE FALSE"):
            r = s.sql_execute(query=q)
            self.assertFalse(r["ok"], q)
            self.assertIn("error", r)

    def test_fuzz_p0_5_evaluator_exceptions_return_envelope(self):
        s = _srv()
        # documented divergences: %0 and unary minus on text return NULL (PG errors)
        self.assertIsNone(s.sql_execute(query="SELECT 1 % 0")["rows"][0][0])
        self.assertIsNone(s.sql_execute(query="SELECT -'a'")["rows"][0][0])
        # arity and type errors are structured parse_error
        for q in ("SELECT ABS()", "SELECT NULLIF()", "SELECT NULLIF(1)",
                  "SELECT LOWER()", "SELECT ROUND(1.5, 1.5)", "SELECT DATE('zzz')",
                  "SELECT SUM(name) FROM public.users", "SELECT AVG(name) FROM public.users"):
            r = s.sql_execute(query=q)
            self.assertFalse(r["ok"], q)
            self.assertEqual(r["error"]["code"], "parse_error", q)

    def test_fuzz_p0_5_join_on_single_relation_no_keyerror(self):
        s = _srv()
        q = ("WITH a AS (SELECT 1 AS id) SELECT COUNT(*) FROM a x "
             "JOIN a y ON x.id = x.id")
        r = s.sql_execute(query=q)
        self.assertTrue(r["ok"])
        self.assertEqual(r["rows"][0][0], 1)
        q2 = ("SELECT COUNT(*) FROM public.users u1 "
              "JOIN public.users u2 ON u1.id = u1.id WHERE u1.id = 5 AND u2.id = 7")
        r2 = s.sql_execute(query=q2)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["rows"][0][0], 1)  # u1=5 x u2=7 pair, ON trivially true

    def test_fuzz_p0_6_quoted_function_head(self):
        s = _srv()
        r = s.sql_validate(query='SELECT "COUNT"(*)')
        self.assertTrue(r["ok"])
        r = s.sql_validate(query='SELECT "pg_sleep"(1)')
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "function_not_allowed")
        self.assertEqual(r["error"]["detail"]["function"], "pg_sleep")


class TestContractP0s(unittest.TestCase):
    """Contract drift class from the contract auditor."""

    def test_contract_p0_1_cross_join_is_warn_not_block(self):
        s = _srv()
        r = s.sql_validate(query="SELECT 1 FROM public.products a CROSS JOIN public.products b")
        self.assertTrue(r["ok"])
        self.assertEqual(r["cost"]["level"], "warn")
        self.assertEqual(r["cost"]["scan_rows_estimate"], 168000)

    def test_contract_p0_3_permission_denied_template(self):
        s = _srv()
        r = s.sql_validate(query="SELECT * FROM public.admin_audit")
        self.assertEqual(r["error"]["code"], "permission_denied")
        self.assertEqual(r["error"]["message"], "no permission to read 'public.admin_audit'")
        self.assertEqual(r["error"]["detail"], {"relation": "public.admin_audit"})
        r2 = s.sql_validate(query="SELECT * FROM pg_catalog.pg_tables")
        self.assertEqual(r2["error"]["detail"]["relation"], "pg_catalog")

    def test_contract_p0_4_nan_infinity_encoding(self):
        v = float("nan")
        from mock_server_v2 import MockNL2SQLServerV2 as V2
        self.assertEqual(V2._encode(v, "double precision"), "NaN")
        self.assertEqual(V2._encode(float("inf"), "double precision"), "Infinity")
        self.assertEqual(V2._encode(float("-inf"), "double precision"), "-Infinity")

    def test_contract_p0_5_unqualified_sequence_unsupported_object(self):
        s = _srv()
        r = s.db_describe_table("orders_seq")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "unsupported_object")
        self.assertIn("'public.orders_seq' is a sequence", r["error"]["message"])
        self.assertEqual(r["error"]["detail"], {"object_type": "sequence"})

    def test_contract_p0_7_parenthesised_select_is_parse_error(self):
        s = _srv()
        r = s.sql_validate(query="(SELECT 1)")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "parse_error")
        self.assertIn("subquer", r["error"]["message"])

    def test_contract_p1_8_into_inside_string_literal_not_rejected(self):
        s = _srv()
        self.assertTrue(s.sql_validate(query="SELECT 'into' AS x")["ok"])


class TestSemanticsFixes(unittest.TestCase):
    """Wrong-data class from the semantics expert (H1-H10)."""

    def test_h1_string_literal_coercion(self):
        s = _srv()
        self.assertEqual(s.sql_execute(
            query="SELECT COUNT(*) FROM users WHERE id = '500'")["rows"][0][0], 1)
        self.assertEqual(s.sql_execute(
            query="SELECT COUNT(*) FROM orders WHERE created_at >= '2024-06-01'")["rows"][0][0], 879)
        self.assertEqual(s.sql_execute(
            query="SELECT COUNT(*) FROM users WHERE id IN ('1','2')")["rows"][0][0], 2)

    def test_h2_h3_division_and_modulo_signs(self):
        s = _srv()
        r = s.sql_execute(query="SELECT -7 / 2 a, 7 / -2 b, -7 % 2 c, 7 % -2 d, 7 / 2 e, 7 % 2 f")
        self.assertEqual(r["rows"][0], [-3, -3, -1, 1, 3, 1])

    def test_h4_cast_float_to_int_rounds(self):
        s = _srv()
        r = s.sql_execute(query="SELECT CAST(2.7 AS integer) a, CAST(-2.7 AS int) b, CAST(3.7 AS int) c")
        self.assertEqual(r["rows"][0], [3, -3, 4])

    def test_h10_round_half_away_from_zero(self):
        s = _srv()
        r = s.sql_execute(query="SELECT ROUND(2.5) a, ROUND(3.5) b, ROUND(-2.5) c")
        self.assertEqual(r["rows"][0], [3, 4, -3])

    def test_h9_date_arithmetic(self):
        s = _srv()
        r = s.sql_execute(query="SELECT DATE '2023-05-31' + 1 a, DATE '2023-05-31' - DATE '2023-05-01' b")
        self.assertEqual(r["rows"][0], ["2023-06-01", 30])

    def test_h6_non_grouped_column_rejected(self):
        s = _srv()
        r = s.sql_execute(query="SELECT status, total_cents, COUNT(*) FROM orders GROUP BY status")
        self.assertFalse(r["ok"])
        self.assertIn("GROUP BY", r["error"]["message"])
        r2 = s.sql_validate(
            query="SELECT status, total_cents, COUNT(*) FROM orders GROUP BY status")
        self.assertFalse(r2["ok"])  # statically decidable: validate must agree

    def test_h5_group_by_resolves_input_column_first(self):
        s = _srv()
        r = s.sql_execute(query="SELECT user_id % 10 AS user_id, COUNT(*) AS n FROM orders GROUP BY user_id")
        self.assertTrue(r["ok"])
        self.assertEqual(r["row_count"], 497)  # distinct input user_id (alias gave 10)

    def test_h7_like_backslash_escape(self):
        s = _srv()
        self.assertIs(s.sql_execute(query="SELECT '100%' LIKE '100\\%'")["rows"][0][0], True)
        self.assertIs(s.sql_execute(query="SELECT 'product_001' LIKE 'product\\_001'")["rows"][0][0], True)

    def test_h8_nulls_first_last(self):
        s = _srv()
        r = s.sql_execute(query="SELECT user_id FROM events ORDER BY user_id ASC NULLS FIRST LIMIT 1")
        self.assertIsNone(r["rows"][0][0])
        r = s.sql_execute(query="SELECT user_id FROM events ORDER BY user_id DESC NULLS LAST LIMIT 3")
        self.assertTrue(all(row[0] == 500 for row in r["rows"]))


class TestFixRegressions(unittest.TestCase):
    """Behaviour that must NOT have changed while fixing the findings."""

    def test_basic_group_and_order(self):
        s = _srv()
        r = s.sql_execute(query="SELECT status, COUNT(*) AS n FROM public.orders GROUP BY status ORDER BY n DESC")
        self.assertTrue(r["ok"])
        self.assertEqual(sum(row[1] for row in r["rows"]), 3000)

    def test_group_by_1_still_positional(self):
        s = _srv()
        r = s.sql_execute(query="SELECT category, COUNT(*) FROM public.products GROUP BY 1 ORDER BY 1")
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["rows"]), 6)

    def test_positive_division_unchanged(self):
        s = _srv()
        self.assertEqual(s.sql_execute(query="SELECT 7 / 2")["rows"][0][0], 3)
        self.assertEqual(s.sql_execute(query="SELECT 7 % 2")["rows"][0][0], 1)

    def test_like_basics_unchanged(self):
        s = _srv()
        self.assertIs(s.sql_execute(query="SELECT LOWER('ABC') LIKE 'a%'")["rows"][0][0], True)
        self.assertTrue(s.sql_execute(query="SELECT COUNT(*) FROM users WHERE name LIKE 'A%'")["ok"])

    def test_case_when_grouping_still_works(self):
        s = _srv()
        r = s.sql_execute(query=(
            "SELECT CASE WHEN total_cents >= 100000 THEN 'big' ELSE 'small' END AS bucket, "
            "COUNT(*) FROM public.orders GROUP BY 1"))
        self.assertTrue(r["ok"])
        self.assertEqual(sum(row[1] for row in r["rows"]), 3000)

    def test_all_failures_keep_envelope_shape(self):
        s = _srv()
        probes = ("SELECT 1 % 0", "SELECT -'a'", "SELECT ABS()", "SELECT 1 LIMIT 'a'",
                  "SELECT 'a'::int", "SELECT * FROM public.admin_audit",
                  "(SELECT 1)", "SELECT CAST(1 AS int(",
                  "SELECT " + "NOT " * 2000 + "1")
        for q in probes:
            for call in (s.sql_validate, s.sql_execute):
                r = call(query=q)
                self.assertIsInstance(r, dict, q)
                self.assertIn("database", r)
                self.assertIn("ok", r)
                if not r["ok"]:
                    e = r["error"]
                    self.assertIsInstance(e["code"], str)
                    self.assertIsInstance(e["message"], str)
                    self.assertIsInstance(e["hint"], str)
        json.dumps(probes)  # sanity: file itself is valid


if __name__ == "__main__":
    unittest.main()
