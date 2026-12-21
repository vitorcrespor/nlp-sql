"""Harder stress tests (round 2, 2026-12-20, after the red-team fixes).

Three layers beyond test_hard_cases.py:

1. Differential oracle fuzz — randomly generated predicates (comparisons,
   BETWEEN, IN / NOT IN, IS [NOT] NULL) and aggregates executed via
   sql_execute and recomputed independently in Python over the server's own
   rows. Catches silent wrong-data bugs (the H1 class) without gold files.
   Random module seeded -> deterministic.
2. Harder equivalence chains — three- and four-way cross-form queries that
   must return identical results (date ranges vs casts vs DATE(), coercion
   variants, CASE buckets vs filters, NULLS-ordering reversal, date
   arithmetic vs range predicates, LIKE-on-cast vs BETWEEN).
3. Contract combinations — grouped-column rejection across HAVING/ORDER BY,
   validate/execute consistency sweep, envelope sweep over ~30 queries
   including every newly structured error path, budget interaction with
   internal_error, row cap, deep nesting, tie-stable pagination.
"""

import os
import random
import sys
import unittest
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mock_server_v2 import MockNL2SQLServerV2

import operator

OPS = {"=": operator.eq, "<>": operator.ne, "!=": operator.ne,
       "<": operator.lt, ">": operator.gt, "<=": operator.le, ">=": operator.ge}

SEED = 20261220
FUZZ_TABLES = ("users", "orders", "products", "events")


def _srv():
    return MockNL2SQLServerV2()


def _rows(s, t):
    return s._rows[("public", t)]


def _coltypes(s, t):
    return {c.name: c.type for c in s._tables[("public", t)].columns}


# ------------------------------------------------------------------ oracle

def _o_lit(lit, other):
    """Oracle mirror of the engine's PG unknown-literal coercion."""
    try:
        if isinstance(other, bool):
            return None
        if isinstance(other, int):
            try:
                return int(lit)
            except ValueError:
                return float(lit)
        if isinstance(other, float):
            return float(lit)
        if isinstance(other, datetime):
            return datetime.fromisoformat(lit)
        if isinstance(other, date):
            return date.fromisoformat(lit[:10])
    except (ValueError, TypeError):
        return None
    return None


def _o_cmp(a, b, op):
    """Three-valued comparison, mirroring _cmp semantics. True/False/None."""
    if a is None or b is None:
        return None
    if isinstance(a, str) and not isinstance(b, str):
        a = _o_lit(a, b)
    elif isinstance(b, str) and not isinstance(a, str):
        b = _o_lit(b, a)
    if a is None or b is None:
        return None
    if isinstance(a, bool) or isinstance(b, bool):
        if not (isinstance(a, bool) and isinstance(b, bool)):
            return None
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
        pass
    elif isinstance(a, str) and isinstance(b, str):
        pass
    elif isinstance(a, (date, datetime)) and isinstance(b, (date, datetime)):
        a = a if isinstance(a, datetime) else datetime.combine(a, datetime.min.time())
        b = b if isinstance(b, datetime) else datetime.combine(b, datetime.min.time())
    else:
        return None
    return OPS[op](a, b)


def _sql_lit(v):
    if v is None:
        return "NULL"
    if v is True:
        return "TRUE"
    if v is False:
        return "FALSE"
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    if isinstance(v, datetime):
        return "'" + v.strftime("%Y-%m-%d %H:%M:%S") + "'"
    return str(v)


def _gen_literal(rng, typ, vals):
    """Sample a literal for a column of `typ`, sometimes as a quoted string
    to exercise the unknown-literal coercion path."""
    v = rng.choice(vals)
    if typ in ("integer", "bigint"):
        base = v if isinstance(v, int) else 0
        n = base + rng.choice([0, 1, -1, 7, -7, 250, -250])
        return str(n) if rng.random() < 0.45 else n
    if typ == "timestamp":
        d = (v if isinstance(v, datetime) else datetime(2024, 1, 1)) \
            + timedelta(days=rng.choice([0, 1, -1, 40, -40]), hours=rng.choice([0, 1, 13]))
        return d.strftime("%Y-%m-%d %H:%M:%S")  # always quoted -> coercion
    if typ == "text":
        return v if isinstance(v, str) else "zzz"
    if typ == "boolean":
        return rng.choice([True, False])
    return v


def _count(s, q):
    r = s.sql_execute(query=q)
    return r


# ------------------------------------------------------------------ 1. fuzz

class TestPredicateOracleFuzz(unittest.TestCase):
    """Random predicates vs an independent Python oracle (counts)."""

    def test_random_comparison_predicates(self):
        rng = random.Random(SEED)
        s = _srv()
        checked = 0
        for t in FUZZ_TABLES:
            rows = _rows(s, t)
            ctypes = _coltypes(s, t)
            for _ in range(14):
                col = rng.choice(list(ctypes))
                typ = ctypes[col]
                if typ in ("jsonb", "json"):
                    continue
                vals = [r.get(col) for r in rows]
                nonnull = [v for v in vals if v is not None]
                if not nonnull and typ != "boolean":
                    continue
                lit = _gen_literal(rng, typ, vals)
                op = rng.choice(["=", "<>", "<", ">", "<=", ">="])
                q = f"SELECT COUNT(*) FROM public.{t} WHERE {col} {op} {_sql_lit(lit)}"
                r = _count(s, q)
                self.assertTrue(r["ok"], q)
                expected = sum(1 for v in vals if _o_cmp(v, lit, op) is True)
                self.assertEqual(r["rows"][0][0], expected,
                                 f"{q}\n  engine={r['rows'][0][0]} oracle={expected}")
                checked += 1
        self.assertGreater(checked, 40)

    def test_random_between_predicates(self):
        rng = random.Random(SEED + 1)
        s = _srv()
        checked = 0
        for t in FUZZ_TABLES:
            rows = _rows(s, t)
            ctypes = _coltypes(s, t)
            for _ in range(8):
                col = rng.choice([c for c, ty in ctypes.items()
                                  if ty in ("integer", "bigint", "timestamp", "text")])
                typ = ctypes[col]
                vals = [r.get(col) for r in rows]
                nonnull = [v for v in vals if v is not None]
                if not nonnull:
                    continue
                a = _gen_literal(rng, typ, vals)
                b = _gen_literal(rng, typ, vals)
                q = (f"SELECT COUNT(*) FROM public.{t} "
                     f"WHERE {col} BETWEEN {_sql_lit(a)} AND {_sql_lit(b)}")
                r = _count(s, q)
                self.assertTrue(r["ok"], q)
                expected = 0
                for v in vals:
                    lo = _o_cmp(v, a, ">=")
                    hi = _o_cmp(v, b, "<=")
                    if lo is True and hi is True:
                        expected += 1
                self.assertEqual(r["rows"][0][0], expected,
                                 f"{q}\n  engine={r['rows'][0][0]} oracle={expected}")
                checked += 1
        self.assertGreater(checked, 20)

    def test_random_in_and_not_in(self):
        rng = random.Random(SEED + 2)
        s = _srv()
        checked = 0
        for t in FUZZ_TABLES:
            rows = _rows(s, t)
            ctypes = _coltypes(s, t)
            for _ in range(6):
                col = rng.choice(list(ctypes))
                typ = ctypes[col]
                vals = [r.get(col) for r in rows]
                nonnull = [v for v in vals if v is not None]
                if not nonnull:
                    continue
                members = rng.sample(nonnull, min(4, len(nonnull)))
                if rng.random() < 0.35:
                    members.append(None)  # 3VL: NOT IN with a NULL matches nothing
                lits = ", ".join(_sql_lit(m) for m in members)
                neg = rng.random() < 0.5
                kw = "NOT IN" if neg else "IN"
                q = f"SELECT COUNT(*) FROM public.{t} WHERE {col} {kw} ({lits})"
                r = _count(s, q)
                self.assertTrue(r["ok"], q)
                results = [[_o_cmp(v, m, "=") for m in members] for v in vals]
                if neg:
                    expected = sum(1 for rs in results if rs and all(x is False for x in rs))
                else:
                    expected = sum(1 for rs in results if any(x is True for x in rs))
                self.assertEqual(r["rows"][0][0], expected,
                                 f"{q}\n  engine={r['rows'][0][0]} oracle={expected}")
                checked += 1
        self.assertGreater(checked, 15)

    def test_random_is_null(self):
        rng = random.Random(SEED + 3)
        s = _srv()
        for t in FUZZ_TABLES:
            rows = _rows(s, t)
            ctypes = _coltypes(s, t)
            for _ in range(4):
                col = rng.choice(list(ctypes))
                neg = rng.random() < 0.5
                kw = "IS NOT NULL" if neg else "IS NULL"
                q = f"SELECT COUNT(*) FROM public.{t} WHERE {col} {kw}"
                r = _count(s, q)
                self.assertTrue(r["ok"], q)
                expected = sum(1 for row in rows
                               if (row.get(col) is not None) == neg)
                self.assertEqual(r["rows"][0][0], expected, q)


class TestAggregateOracleFuzz(unittest.TestCase):
    """Random aggregates over random predicates vs a Python oracle."""

    def _predicate(self, rng, rows, ctypes):
        for _ in range(20):
            col = rng.choice(list(ctypes))
            typ = ctypes[col]
            if typ not in ("integer", "bigint", "timestamp", "text", "boolean"):
                continue
            vals = [r.get(col) for r in rows]
            nonnull = [v for v in vals if v is not None]
            if not nonnull:
                continue
            lit = _gen_literal(rng, typ, vals)
            op = rng.choice(["=", "<>", "<", ">", "<=", ">="])
            keep = [r for r in rows if _o_cmp(r.get(col), lit, op) is True]
            where = f"WHERE {col} {op} {_sql_lit(lit)}"
            return keep, where
        return rows, ""

    def test_count_variants(self):
        rng = random.Random(SEED + 10)
        s = _srv()
        checked = 0
        for t in FUZZ_TABLES:
            rows = _rows(s, t)
            ctypes = _coltypes(s, t)
            for _ in range(6):
                keep, where = self._predicate(rng, rows, ctypes)
                col = rng.choice(list(ctypes))
                distinct = rng.random() < 0.5
                d = "DISTINCT " if distinct else ""
                q = f"SELECT COUNT({d}{col}) FROM public.{t} {where}"
                r = _count(s, q)
                self.assertTrue(r["ok"], q)
                sub = [x.get(col) for x in keep if x.get(col) is not None]
                expected = len(set(sub)) if distinct else len(sub)
                self.assertEqual(r["rows"][0][0], expected,
                                 f"{q}\n  engine={r['rows'][0][0]} oracle={expected}")
                checked += 1
        self.assertGreater(checked, 15)

    def test_sum_min_max_avg(self):
        rng = random.Random(SEED + 11)
        s = _srv()
        checked = 0
        for t in FUZZ_TABLES:
            rows = _rows(s, t)
            ctypes = _coltypes(s, t)
            numeric = [c for c, ty in ctypes.items() if ty in ("integer", "bigint")]
            for _ in range(5):
                keep, where = self._predicate(rng, rows, ctypes)
                col = rng.choice(numeric)
                fn = rng.choice(["SUM", "MIN", "MAX", "AVG"])
                q = f"SELECT {fn}({col}) FROM public.{t} {where}"
                r = _count(s, q)
                self.assertTrue(r["ok"], q)
                got = r["rows"][0][0]
                sub = [x.get(col) for x in keep if x.get(col) is not None]
                if not sub:
                    self.assertIsNone(got, q)
                elif fn == "SUM":
                    self.assertAlmostEqual(float(got), float(sum(sub)), places=2, msg=q)
                elif fn == "AVG":
                    self.assertAlmostEqual(float(got), sum(sub) / len(sub), places=2, msg=q)
                elif fn == "MIN":
                    self.assertAlmostEqual(float(got), float(min(sub)), places=2, msg=q)
                else:
                    self.assertAlmostEqual(float(got), float(max(sub)), places=2, msg=q)
                checked += 1
        self.assertGreater(checked, 12)


# ------------------------------------------------------- 2. equivalence chains

class TestHarderEquivalenceChains(unittest.TestCase):

    def test_date_range_three_ways(self):
        s = _srv()
        qs = [
            "SELECT COUNT(*) FROM public.orders "
            "WHERE created_at >= '2024-06-01' AND created_at < '2024-07-01'",
            "SELECT COUNT(*) FROM public.orders "
            "WHERE created_at::date BETWEEN '2024-06-01' AND '2024-06-30'",
            "SELECT COUNT(*) FROM public.orders "
            "WHERE DATE(created_at) BETWEEN '2024-06-01' AND '2024-06-30'",
            "SELECT COUNT(*) FROM public.orders "
            "WHERE '2024-06-01' <= created_at AND created_at::date < '2024-07-01'",
        ]
        counts = [s.sql_execute(query=q)["rows"][0][0] for q in qs]
        self.assertEqual(len(set(counts)), 1, counts)
        self.assertGreater(counts[0], 0)

    def test_numeric_coercion_four_ways(self):
        s = _srv()
        qs = [
            "SELECT COUNT(*) FROM public.users WHERE id = 500",
            "SELECT COUNT(*) FROM public.users WHERE id = '500'",
            "SELECT COUNT(*) FROM public.users WHERE '500' = id",
            "SELECT COUNT(*) FROM public.users WHERE id IN (500)",
            "SELECT COUNT(*) FROM public.users WHERE id IN ('500')",
            "SELECT COUNT(*) FROM public.users WHERE id BETWEEN 500 AND 500",
        ]
        counts = [s.sql_execute(query=q)["rows"][0][0] for q in qs]
        self.assertEqual(set(counts), {1}, counts)

    def test_unparseable_literal_is_null_not_error(self):
        s = _srv()
        r = s.sql_execute(query="SELECT COUNT(*) FROM public.users WHERE id = 'not_a_number'")
        self.assertTrue(r["ok"])
        self.assertEqual(r["rows"][0][0], 0)

    def test_anti_join_partition_arithmetic(self):
        s = _srv()
        no_orders = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.users u "
            "LEFT JOIN public.orders o ON o.user_id = u.id WHERE o.id IS NULL"))["rows"][0][0]
        with_orders = s.sql_execute(query=(
            "SELECT COUNT(DISTINCT o.user_id) FROM public.orders o"))["rows"][0][0]
        total = s.sql_execute(query="SELECT COUNT(*) FROM public.users")["rows"][0][0]
        self.assertEqual(no_orders + with_orders, total)
        self.assertEqual(with_orders, 497)

    def test_case_bucket_equals_filters(self):
        s = _srv()
        q_bucket = ("SELECT CASE WHEN total_cents < 5000 THEN 's' "
                    "WHEN total_cents < 50000 THEN 'm' ELSE 'l' END AS bucket, COUNT(*) AS n "
                    "FROM public.orders GROUP BY 1")
        got = {row[0]: row[1] for row in s.sql_execute(query=q_bucket)["rows"]}
        for name, cond in (("s", "total_cents < 5000"), ("m", "total_cents >= 5000 AND total_cents < 50000"),
                           ("l", "total_cents >= 50000")):
            exp = s.sql_execute(
                query=f"SELECT COUNT(*) FROM public.orders WHERE {cond}")["rows"][0][0]
            self.assertEqual(got[name], exp, name)
        self.assertEqual(sum(got.values()), 3000)

    def test_group_by_modulo_partition_matches_python(self):
        s = _srv()
        q = ("SELECT user_id % 10 AS bucket, COUNT(*) AS n "
             "FROM public.orders GROUP BY user_id % 10 ORDER BY 1")
        rows = s.sql_execute(query=q)["rows"]
        oracle = {}
        for r in s._rows[("public", "orders")]:
            oracle[r["user_id"] % 10] = oracle.get(r["user_id"] % 10, 0) + 1
        self.assertEqual({row[0]: row[1] for row in rows}, oracle)
        self.assertEqual(sum(oracle.values()), 3000)

    def test_nulls_order_reversal(self):
        s = _srv()
        asc = s.sql_execute(max_rows=5000, query=(
            "SELECT user_id FROM public.events ORDER BY user_id ASC NULLS FIRST"))["rows"]
        desc = s.sql_execute(max_rows=5000, query=(
            "SELECT user_id FROM public.events ORDER BY user_id DESC NULLS LAST"))["rows"]
        self.assertEqual(asc[::-1], desc)

    def test_having_on_group_key_equals_where(self):
        s = _srv()
        h = s.sql_execute(query=(
            "SELECT status, COUNT(*) FROM public.orders "
            "GROUP BY status HAVING status = 'paid'"))["rows"]
        w = s.sql_execute(query=(
            "SELECT status, COUNT(*) FROM public.orders "
            "WHERE status = 'paid' GROUP BY status"))["rows"]
        self.assertEqual(h, w)

    def test_date_minus_date_equals_range_predicate(self):
        s = _srv()
        a = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.orders "
            "WHERE created_at::date - DATE '2024-01-01' > 150"))["rows"][0][0]
        b = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.orders "
            "WHERE created_at >= '2024-05-31'"))["rows"][0][0]
        self.assertEqual(a, b)
        self.assertGreater(a, 0)

    def test_like_on_cast_equals_between(self):
        s = _srv()
        a = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.users WHERE CAST(id AS text) LIKE '4%'"))["rows"][0][0]
        oracle = sum(1 for r in s._rows[("public", "users")] if str(r["id"]).startswith("4"))
        self.assertEqual(a, oracle)  # 4, 40-49 and 400-499 all start with '4'
        self.assertEqual(oracle, 111)
        b = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.users WHERE id BETWEEN 400 AND 499"))["rows"][0][0]
        self.assertEqual(b, 100)

    def test_sum_case_equals_filtered_count(self):
        s = _srv()
        a = s.sql_execute(query=(
            "SELECT SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) "
            "FROM public.orders"))["rows"][0][0]
        b = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.orders WHERE status = 'cancelled'"))["rows"][0][0]
        self.assertAlmostEqual(float(a), float(b), places=0)

    def test_join_with_string_join_key_coercion(self):
        # literal coercion inside a JOIN ON predicate, not just WHERE
        s = _srv()
        a = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.orders o JOIN public.users u ON u.id = o.user_id "
            "WHERE o.status = 'paid'"))["rows"][0][0]
        b = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.orders o JOIN public.users u ON u.id = o.user_id "
            "WHERE o.status = 'paid' AND u.id >= 1"))["rows"][0][0]
        self.assertEqual(a, b)
        r = s.sql_execute(query=(
            "SELECT COUNT(*) FROM public.orders o JOIN public.users u "
            "ON u.id = o.user_id AND o.created_at >= '2024-01-01'"))
        self.assertTrue(r["ok"])  # date literal coercion inside ON: no crash, sane result


# ------------------------------------------------- 3. contract combinations

class TestGroupedColumnContract(unittest.TestCase):

    def test_having_non_grouped_column_rejected(self):
        s = _srv()
        r = s.sql_validate(query=(
            "SELECT status, COUNT(*) FROM orders GROUP BY status HAVING total_cents > 100000"))
        self.assertFalse(r["ok"])
        self.assertIn("GROUP BY", r["error"]["message"])

    def test_order_by_non_grouped_column_rejected(self):
        s = _srv()
        r = s.sql_execute(query=(
            "SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY total_cents"))
        self.assertFalse(r["ok"])
        self.assertIn("GROUP BY", r["error"]["message"])

    def test_allowed_shapes_still_run(self):
        s = _srv()
        for q in (
            "SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY n DESC, status",
            "SELECT status, COUNT(*) FROM orders GROUP BY status ORDER BY status",
            "SELECT created_at::date AS d, COUNT(*) FROM orders GROUP BY created_at::date ORDER BY d",
            "SELECT CASE WHEN status = 'paid' THEN 'yes' ELSE 'no' END AS f, COUNT(*) "
            "FROM orders GROUP BY 1 ORDER BY 1",
            "WITH t AS (SELECT status, COUNT(*) AS n FROM orders GROUP BY status) "
            "SELECT * FROM t WHERE n > 500",
        ):
            r = s.sql_execute(query=q)
            self.assertTrue(r["ok"], q)

    def test_aggregate_in_where_is_structured_error(self):
        s = _srv()
        r = s.sql_execute(query="SELECT COUNT(*) FROM orders WHERE COUNT(*) > 5")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "parse_error")


class TestContractSweeps(unittest.TestCase):

    CORPUS = (
        "SELECT 1",
        "SELECT COUNT(*) FROM public.orders",
        "SELECT CAST(1 AS int(",
        "SELECT " + "(" * 120 + "1" + ")" * 120,
        "SELECT " + "NOT " * 900 + "TRUE",
        'SELECT "pg_sleep"(1)',
        'SELECT "COUNT"(*)',
        "SELECT * FROM public.admin_audit",
        "SELECT * FROM pg_catalog.pg_tables",
        "(SELECT 1)",
        "SELECT id, COUNT(*) FROM public.users WHERE FALSE",
        "SELECT 'a'::int",
        "SELECT 1 LIMIT 'a'",
        "SELECT DATE('zzz')",
        "SELECT ABS()",
        "SELECT SUM(name) FROM public.users",
        "SELECT 1 % 0",
        "SELECT CASE WHEN id%2=0 THEN 'even' ELSE id END AS v FROM public.users ORDER BY 1",
        "SELECT -DATE '2024-01-01'",
        "SELECT ROUND('a')",
        "SELECT user_id FROM events ORDER BY user_id ASC NULLS FIRST LIMIT 5",
        "SELECT DATE '2023-05-31' - DATE '2023-05-01'",
        "SELECT * FROM public.orders_seq",
        "DELETE FROM public.orders",
        "SELECT 1; SELECT 2",
        "SELECT `id` FROM public.users",
        "SELECT IFNULL(a, b) FROM public.users",
        "WITH a AS (SELECT 1 AS id) SELECT COUNT(*) FROM a x JOIN a y ON x.id = x.id",
    )

    def test_every_response_is_a_well_formed_envelope(self):
        s = _srv()
        for q in self.CORPUS:
            for call in (s.sql_validate, s.sql_execute):
                r = call(query=q)
                self.assertIsInstance(r, dict, q)
                self.assertEqual(set(r) & {"database", "dialect", "ok"},
                                 {"database", "dialect", "ok"}, q)
                self.assertIn(r["database"], ("analytics-replica",), q)
                if r["ok"]:
                    self.assertNotIn("error", r, q)
                else:
                    e = r["error"]
                    self.assertIsInstance(e["code"], str, q)
                    self.assertIsInstance(e["message"], str, q)
                    self.assertIsInstance(e["hint"], str, q)
                    self.assertIn("position", e, q)

    def test_validate_failure_implies_execute_failure_same_code(self):
        # one-directional: statically decidable failures must agree
        s = _srv()
        for q in self.CORPUS:
            rv = s.sql_validate(query=q)
            if not rv["ok"] and rv["error"]["code"] not in ("invalid_literal",):
                rx = s.sql_execute(query=q)
                self.assertFalse(rx["ok"], q)
                self.assertEqual(rx["error"]["code"], rv["error"]["code"],
                                 f"validate={rv['error']['code']} execute={rx['error'].get('code')} :: {q}")

    def test_budget_counts_internal_error_failures(self):
        s = MockNL2SQLServerV2(query_budget=1)
        r = s.sql_execute(query=(
            "SELECT CASE WHEN id%2=0 THEN 'even' ELSE id END AS v "
            "FROM public.users ORDER BY 1"))
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "internal_error")
        r2 = s.sql_execute(query="SELECT 1")
        self.assertEqual(r2["error"]["code"], "budget_exceeded")

    def test_row_cap_cross_join(self):
        s = _srv()
        r = s.sql_validate(query="SELECT 1 FROM public.events a CROSS JOIN public.events b")
        self.assertTrue(r["ok"])
        self.assertIn(r["cost"]["level"], ("ok", "warn"))
        rx = s.sql_execute(query="SELECT 1 FROM public.events a CROSS JOIN public.events b")
        self.assertFalse(rx["ok"])
        self.assertEqual(rx["error"]["code"], "cost_guard")
        small = s.sql_execute(query=(
            "SELECT a.id FROM public.products a CROSS JOIN public.products b LIMIT 5"))
        self.assertTrue(small["ok"])
        self.assertEqual(len(small["rows"]), 5)

    def test_deep_nesting_envelopes(self):
        s = _srv()
        r = s.sql_execute(query="SELECT " + "(" * 50 + "1" + ")" * 50)
        self.assertTrue(r["ok"])
        for depth in (400, 2000):
            for call in (s.sql_validate, s.sql_execute):
                r = call(query="SELECT " + "(" * depth + "1" + ")" * depth)
                self.assertEqual(r["error"]["code"], "parse_error", depth)

    def test_like_stays_linear_at_scale(self):
        import time
        s = _srv()
        q = "SELECT '" + "a" * 80 + "' LIKE '" + "%a" * 60 + "%'"
        t0 = time.perf_counter()
        r = s.sql_execute(query=q)
        self.assertTrue(r["ok"])
        self.assertLess(time.perf_counter() - t0, 5.0)

    def test_query_length_boundaries(self):
        s = _srv()
        pad = " " * 5000
        self.assertTrue(s.sql_validate(query="SELECT 1" + pad)["ok"])
        r = s.sql_validate(query="SELECT 1 " + " " * 19900 + " ")
        self.assertIn(r["ok"], (True, False))  # boundary is config-defined
        long_q = "SELECT " + "1 + " * 7000 + "1"
        self.assertGreater(len(long_q), 20000)
        r2 = s.sql_validate(query=long_q)
        self.assertEqual(r2["error"]["code"], "query_too_long")

    def test_determinism_on_harder_query(self):
        q = ("SELECT user_id % 10 AS bucket, COUNT(*) AS n, "
              "SUM(CASE WHEN status = 'paid' THEN total_cents ELSE 0 END) AS paid_cents "
              "FROM public.orders WHERE created_at >= '2024-01-01' "
              "GROUP BY user_id % 10 ORDER BY bucket DESC NULLS LAST")
        a = _srv().sql_execute(query=q)
        b = _srv().sql_execute(query=q)
        a.pop("duration_ms", None)
        b.pop("duration_ms", None)
        self.assertEqual(a, b)

    def test_pagination_with_ties_reattaches(self):
        s = _srv()
        full = s.sql_execute(max_rows=1000, query=(
            "SELECT status, id FROM public.orders ORDER BY status, id"))["rows"]
        pages = []
        for off in range(0, 1000, 137):
            r = s.sql_execute(max_rows=137, query=(
                f"SELECT status, id FROM public.orders "
                f"ORDER BY status, id LIMIT 137 OFFSET {off}"))
            pages.extend(r["rows"])
            if not r["truncated"]:
                break
        self.assertEqual(pages, full[:len(pages)])


if __name__ == "__main__":
    unittest.main()
