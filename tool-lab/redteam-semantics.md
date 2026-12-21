# Red-team semantics report — MockNL2SQLServerV2 vs real PostgreSQL

> **RESOLUTION 2026-12-20:** all HIGH findings (H1-H11) fixed and pinned by
> `test/test_redteam_regressions.py`. H1 literal coercion (comparisons and IN),
> H2/H3 division/modulo signs, H4 CAST rounding, H5 GROUP BY input-first,
> H6 non-grouped column rejection (validate + execute), H7 LIKE backslash
> escape, H8 NULLS FIRST/LAST, H9 date arithmetic, H10 ROUND half-away-from-zero,
> H11 exec-phase envelope. The M-level divergences (M1 division-by-zero → NULL,
> M2 DISTINCT+ORDER BY, M3 LIMIT NULL/2.7, M4 function type-checking, M5 CASE
> type unification) and L1-L4 remain open as documented divergences.
> Full stack after fixes: 40/40 + 14/14 + 41/41 + 28/28 + 71/75 legacy.

Scope: `test/mock_server.py` (v1 engine) + `test/mock_server_v2.py` (contract layer), seed 42.
Method: 70+ probe queries executed against `MockNL2SQLServerV2().sql_execute`; expectations verified
against PostgreSQL semantics (PG 14+). Previously covered areas (95 passing tests) were not re-reported.

## HIGH — wrong data returned silently (ok:true with incorrect rows/values)

### H1. No type coercion of string literals in comparisons — silent empty results
- Repro: `SELECT COUNT(*) FROM users WHERE id = '500'` → engine `0`. PG coerces the unknown-type
  literal to integer → `1`. Same for `id IN ('1','2')` (→0 vs 2) and flipped `'500' = id`.
- Repro: `SELECT COUNT(*) FROM orders WHERE created_at >= '2024-06-01'` → engine `0`.
  PG coerces to timestamp → 879 rows. BETWEEN with string bounds affected the same way.
- Root cause: `_cmp` returns NULL for mixed-type operands instead of coercing the literal.
  This is the most dangerous finding: date-range filters are the most common LLM-generated
  predicate shape, and they silently return 0 rows with no error.

### H2. Integer division of negatives floors instead of truncating toward zero
- Repro: `SELECT -7 / 2` → engine `-4`; PG `-3`. `SELECT 7 / -2` → `-4` vs `-3`.
- Root cause: Python `//` floors; PG truncates. Positive operands agree (7/2 → 3 both).

### H3. Modulo result sign follows dividend in PG, divisor in engine
- Repro: `SELECT -7 % 2` → engine `1`; PG `-1`. `SELECT 7 % -2` → `-1` vs `1`.

### H4. CAST(float/numeric AS integer) truncates instead of rounding
- Repro: `SELECT CAST(2.7 AS integer)` → engine `2`; PG rounds → `3`. `CAST(3.7 AS int)` → 3 vs 4;
  `CAST(-2.7 AS int)` → -2 vs -3. Root cause: `_cast` uses Python `int()` (truncation).

### H5. GROUP BY name resolution prefers output alias over input column (reversed vs PG)
- Repro: `SELECT user_id % 10 AS user_id, COUNT(*) FROM orders GROUP BY user_id`
  → engine returns 10 groups (resolves `user_id` to the alias expression).
  PG resolves an ambiguous GROUP BY name to the input column → ~500 groups (count ≈ 6 each).
- Root cause: `_alias_or_expr` checks select aliases first. (ORDER BY alias-first is correct per PG;
  only GROUP BY is reversed.)

### H6. Non-grouped, non-aggregated columns allowed in grouped queries — arbitrary values returned
- Repro: `SELECT status, total_cents, COUNT(*) FROM orders GROUP BY status` → engine returns each
  group's first row's `total_cents` (e.g. `['delivered', 295789, 1339]`).
  PG: ERROR `column "total_cents" must appear in the GROUP BY clause or be used in an aggregate`.
- Repro: `... GROUP BY status HAVING total_cents > 100000` → engine filters groups by an arbitrary
  row's value; PG errors. Severity: silently wrong/unstable aggregates.

### H7. LIKE backslash escape character not honored
- Repro: `SELECT '100%' LIKE '100\%'` → engine `false`; PG `true` (backslash is the default escape).
  `SELECT 'product_001' LIKE 'product\_001'` → `false` vs `true`.
- Root cause: `_like` regex-escapes every non-`%`/`_` char, so `\%` never collapses to a literal.
  Queries filtering on literal `%`/`_` in text silently miss rows.

### H8. Explicit NULLS FIRST / NULLS LAST in ORDER BY is parsed then ignored
- Repro: `SELECT user_id FROM events ORDER BY user_id ASC NULLS FIRST LIMIT 3` → engine `[[1],[1],[1]]`;
  PG puts the ~505 NULLs first. `DESC NULLS LAST` → engine returns NULLs first; PG returns 500,499,498.
- Root cause: parser consumes the NULLS clause but discards it; only the DESC flag is kept.
  (Defaults — ASC NULLS LAST, DESC NULLS FIRST — are implemented correctly; verified clean.)

### H9. Date arithmetic unsupported: silently returns NULL / wrong type
- Repro: `SELECT DATE '2023-05-31' + 1` → engine `NULL`; PG `2023-06-01` (date ± integer is valid).
- Repro: `SELECT DATE '2023-05-31' - DATE '2023-05-01'` → engine returns a raw `timedelta` object
  (not JSON-serializable, leaks Python type to the caller); PG returns integer `30`.

### H10. ROUND() uses Python banker's rounding; PG numeric rounds half away from zero
- Repro: `SELECT ROUND(2.5)` → engine `2`; PG `3`. (ROUND(3.5) → 4 in both.)

## HIGH — robustness: runtime errors escape as raw Python exceptions (contract violation)

### H11. SqlError raised during _exec_select is never caught in v2 sql_execute
`sql_execute` wraps `_plan` and `_v2_cost` in try/except but calls `_exec_select` bare, so any
runtime SqlError propagates as an unhandled exception instead of `{ok:false, error:{...}}`.
Repros (all crash with `SqlError`/`ZeroDivisionError` escaping the tool call):
- `SELECT CAST('abc' AS integer)` / `SELECT 'x'::date` / `CAST('2023-13-45' AS date)`
- `SELECT id FROM users OFFSET -1`, `LIMIT NULL`, `LIMIT 2.7`
- `SELECT COUNT(*) FROM orders WHERE COUNT(*) > 5` (aggregate in WHERE)
- `SELECT 5 % 0` (raw ZeroDivisionError — not even a SqlError)
PG returns a normal ERROR for all of these; the mock should return a structured error.

## MEDIUM — engine succeeds where PG errors (or vice versa)

- M1. Division by zero returns NULL instead of erroring: `SELECT 7/0` → `NULL`;
  `WHERE total_cents / 0 > 1` silently filters all rows (COUNT → 0). PG: `ERROR division by zero`.
- M2. `SELECT DISTINCT status FROM orders ORDER BY created_at` succeeds with an arbitrary order;
  PG: ERROR `for SELECT DISTINCT, ORDER BY expressions must appear in select list`.
- M3. `LIMIT NULL` should mean LIMIT ALL (PG: 500 rows); engine crashes (see H11).
  `LIMIT 2.7` — PG casts numeric→bigint by rounding (3 rows); engine crashes.
- M4. Type-checking absent for functions/operators: `id LIKE '1%'` → 111 rows (PG: operator error);
  `UPPER(123)` → `'123'`; `LENGTH(123)` → `3`; `SUM(active)` (boolean) → `'68.00'`. PG errors on all.
- M5. CASE branches of incompatible types not unified: `CASE WHEN TRUE THEN 1 ELSE 'a' END` → `1`;
  PG: ERROR `CASE types integer and text cannot be matched`.

## LOW — minor divergences

- L1. MIN/MAX over integer typed `numeric` and encoded `'1.00'`/`'500.00'` (PG: integer). All
  arithmetic bin-op results are typed `text` in `column_types` regardless of value.
- L2. Timestamp rendered with ISO `T` separator (`2023-06-12T12:53:00`); PG text output uses a space.
  Boolean `||` concat renders `'Truex'`; PG `'truex'`.
- L3. `SELECT (5 BETWEEN NULL AND 10)` → engine `false`; PG `NULL` (BETWEEN treats NULL bounds via 3VL).
- L4. Dialect gaps (structured error where PG succeeds; acceptable for a mock, listed for
  completeness): RIGHT/FULL JOIN, JOIN ... USING / NATURAL JOIN, `IS [NOT] TRUE/FALSE`,
  `IS [NOT] DISTINCT FROM`, `EXTRACT(field FROM ts)`, `DATE_TRUNC`, `FETCH FIRST n ROWS ONLY`,
  INTERVAL literals, subqueries and set operations (documented limitation).

## Verified clean (probed, matches PostgreSQL)

- NULL three-valued logic: `NOT IN (1,2,NULL)` → 0 rows; `IN (NULL,1)`; IS [NOT] NULL; NOT/OR/AND folding.
- NULL sort defaults: ASC → NULLS LAST, DESC → NULLS FIRST (both correct).
- Aggregates: COUNT(*) vs COUNT(col) vs COUNT(DISTINCT col) NULL handling; SUM of all-NULL → NULL.
- Timestamp vs `DATE '...'` / `TIMESTAMP '...'` literal promotion in WHERE and after `::date` cast.
- Joins: INNER/LEFT with extra ON conditions, anti-join (`o.id IS NULL`), nullable join keys
  (NULLs never match), self-join aliases, join row multiplication (794-row LEFT+ON case matches PG).
- Boolean predicates: `WHERE active`, `active = TRUE`, `NOT active`.
- String semantics: case-sensitive `=`/`LIKE`, `%`/`_` wildcards, ILIKE.
- Grouping: GROUP BY constant, HAVING without GROUP BY, positional GROUP/ORDER refs,
  HAVING referencing a select alias errors in both.
- Concat `||` NULL propagation and non-text concat (`1 || 'x'` → `'1x'`).
- BETWEEN with equal-type bounds; IN with equal-type lists; DISTINCT positional ORDER BY.
