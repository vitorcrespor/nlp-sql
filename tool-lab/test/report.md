# nl2sql tool-suite spec: contract test report (TESTER, blind)

Spec under test: `~/.catpaw/skills/nl2sql/references/tools.md`
Harness: `mock_server.py` (pure stdlib mock of the 4 tools) + `test_contracts.py` (unittest).
Run: `cd tool-lab/test && python -m unittest test_contracts -v`

## 1. Test results

| Metric | Value |
|---|---|
| Tests run | 75 |
| Passed | 73 |
| Failed (intentional, spec bugs) | 2 test methods (3 sub-test failures) |
| Errors | 0 |
| Duration | ~3.5 s |

The only failing tests are `SpecLiteralContract.test_spec_execute_examples_carry_database_identifier`
and `SpecLiteralContract.test_spec_timeout_code_is_in_the_fixed_enum`. They read the spec text itself and
fail because the spec contradicts its own intro (section 3). They are kept failing on purpose and are
**not** marked `expectedFailure`, so the suite exits non-zero until the spec is fixed.

Coverage summary (all passing):

- `DatabaseIdentifierContract`: `database` present and identical in 9 response shapes (success and error of every tool), configurable, JSON-serializable.
- `ListTablesContract` (12): happy path, keyword matching table / column / description, case-insensitive substring, relevance ordering, no-keyword ordering, 25-table cap (verified with 30 extra tables), empty result, restricted table hidden, empty keyword.
- `DescribeTableContract` (9): shape matches the spec example (types, PK, FK, indexes, status enum), unqualified name, sample_values frequency order and 5-cap, `null` for wide columns, cardinality threshold boundary, unknown table, restricted table.
- `ValidateContract` (26): ok shape, qualified `tables_referenced`, warning thresholds (full scan of 48M rows warns; indexed equality and small tables do not; 10 % range slice of orders = 4.82M and still warns), `parse_error` with `did you mean` + `position`, syntax error, unknown function, ambiguous column, `not_select` (11 statements incl. `SELECT INTO`, `FOR UPDATE`, `EXPLAIN`, `COPY`), `multiple_statements` (5 forms), trailing semicolon allowed, empty statement, `permission_denied`, `dialect_error` (6 dialects), postgres syntax accepted, `cost_guard`, CTE accepted, validate executes nothing, error precedence.
- `ExecuteContract` (24): happy path, column alignment, ISO dates, filter/join/order/limit, operator set, `SELECT` without FROM, default `max_rows` truncation + `truncated`, exact-boundary truncation, `row_count` semantics, clamp to 5000, invalid `max_rows`, in-query `LIMIT` vs `max_rows`, non-SELECT / multi-statement rejection, structured error keys, timeout message/hint, replaceable timeout hook, same codes as validate, shared-guard parity over 8 queries, query budget, CTE execution.
- `ErrorCodeEnumContract` (4): every code in the spec enum is actually triggered in both `sql_validate` and `sql_execute`; mock enum equals the spec text; `timeout` documented as execute-only.

## 2. Spec gaps -> arbitrary choice made

Each item is a place where the spec is silent or admits several readings. The choice is pinned by a
`GAP:` comment in the test and a module constant in the mock.

| # | Spec gap | Choice made |
|---|---|---|
| 1 | `cost_guard` is in the enum but the spec never says when it fires (`cost.warning` is "advisory"). | Hard reject when `rows_scanned_estimate > COST_GUARD_ROWS` (1e9); advisory `warning` when `>= COST_WARNING_ROWS` (1e6). |
| 2 | Warning text says "full scan on orders (48M rows)" while the example estimate is 1.2M; unclear whether `rows_scanned_estimate` means scanned or output rows, or whether the warning keys on scan type or size. | Estimate = rows scanned: full table unless a predicate hits an indexed/PK column (equality -> rows/distinct, range -> 10 %, IN -> proportional); sum inside join-connected components, product across unconnected ones. Warning iff estimate >= 1e6; text lists full-scanned tables >= 1e6 rows. |
| 3 | "low-cardinality" has no number. | `LOW_CARDINALITY_MAX_DISTINCT = 20` distinct values (counted on physical rows); ties broken by value. |
| 4 | "`null` for wide ones" could mean JSON null or an omitted key. | Key always present, value `null` (`None`). |
| 5 | "sorted by relevance" is undefined; "description names" is undefined. | Score 3 table-name / 2 any-column / 1 table-description substring; ties by `row_estimate` desc. Only the table description is searched (column descriptions are not in the list output). |
| 6 | `keyword: ""` — omitted or empty? | Empty / whitespace keyword is treated as omitted. |
| 7 | Does the schema name participate in matching? | No: `public` matches nothing; `orders` and `public.orders` both match `orders`. |
| 8 | No-keyword order "25 largest/most-documented". | Sorted by `row_estimate` desc. |
| 9 | Should tables without a SELECT grant appear in `db_list_tables`? | Hidden (mirrors `information_schema` visibility); the mock has `public.admin_audit` for this. |
| 10 | No error shape or code for `db_describe_table` failures. | `{database, error: {code: "table_not_found", message, hint}}`; restricted table -> `permission_denied`. New code outside the enum. |
| 11 | `table` parameter: qualified only? | Unqualified names default to `public`; lookups are case-insensitive. |
| 12 | `max_rows` "max: 5000" — clamp or reject? What about 0, negatives, non-integers? | `> 5000` clamped to 5000; `< 1`, `bool`, float, string -> `ValueError` (treated as MCP parameter validation). |
| 13 | `truncated` when exactly `max_rows` rows exist; `row_count` = returned or matched? | Fetch-one-more semantics: `truncated` only when more than `max_rows` rows matched; `row_count` = rows returned. |
| 14 | Is a trailing `;` a second (empty) statement? | Allowed; only non-empty statements are counted. |
| 15 | "exactly one SELECT statement": is `WITH ... SELECT` one statement? `SELECT INTO` / `FOR UPDATE` are SELECTs that write / lock. | `WITH ... SELECT` accepted; `INTO` and `FOR UPDATE/SHARE` -> `not_select` with a read-only hint. |
| 16 | Precedence when several codes apply to one query. | `multiple_statements > not_select > dialect_error > parse_error > permission_denied > cost_guard`. |
| 17 | `position` base and target. | 1-based character offset of the offending column / token. |
| 18 | Code for an unknown table, and for system schemas. | Unknown relation -> `parse_error` ("relation does not exist", Postgres behaviour); `pg_catalog.*` / `information_schema.*` -> `permission_denied`. |
| 19 | What counts as a dialect error. | Backticks, `[brackets]`, `TOP`, `LIMIT a, b`, MySQL/MSSQL-only functions (`IFNULL`, `ISNULL`, `LEN`, `DATE_FORMAT`, `DATEDIFF`, `YEAR`...). Postgres `::` casts and quoted identifiers are accepted. |
| 20 | Unqualified table names in queries. | Resolved against `public`; `tables_referenced` is always schema-qualified and de-duplicated. |
| 21 | Optional per-conversation query budget has no error code. | `query_budget` counts `sql_execute` calls only; exhaustion -> code `budget_exceeded` (outside the enum). |
| 22 | Does `sql_execute` carry an `ok` field like `sql_validate`? Is `hint` always present? | Followed the examples: no `ok` on `sql_execute`; `hint` key always present on errors (may be `null`), `position` only for parse errors. |
| 23 | Wire type of date / timestamp values. | ISO-8601 strings. |
| 24 | How the 10 s timeout manifests for testing. | `timeout_hook(query, cost)`; default simulates via `pg_sleep(n > 10)`. |
| 25 | Is `dialect` returned by tools other than `db_describe_table`? | Only in `db_describe_table`, as the examples show. |

Total: 25 gaps.

## 3. Spec bugs

| # | Bug | Evidence |
|---|---|---|
| 1 | The intro promises that all tools "share the same database identifier in responses", but both `sql_execute` examples (success and error) omit `database`. An agent following the examples cannot detect talking to a second database during execution. | Failing test `test_spec_execute_examples_carry_database_identifier` (both sub-tests). |
| 2 | `sql_execute`'s example error uses `code: "timeout"`, which is not in the "fixed enum" `parse_error \| not_select \| multiple_statements \| permission_denied \| dialect_error \| cost_guard`. An agent repairing "against the code" has no contract for the most likely runtime failure. The enum is also defined only under `sql_validate`, although `sql_execute` emits codes too. | Failing test `test_spec_timeout_code_is_in_the_fixed_enum`. |
| 3 | (Wording) "Rejects non-SELECT (codes: `not_select`, `multiple_statements`)" — `multiple_statements` is not a non-SELECT case, so the sentence mis-describes the guard. Not testable mechanically; recorded for the designer. | Read from spec text. |

Total: 3 bugs (2 verified by failing tests, 1 wording).

Observation, not counted as a bug: the `cost_guard` enum entry and the "advisory" warning can coexist only if
there are two thresholds; the spec should state both (see gap 1).

## 4. Mock limitations (so the judge can weigh results)

- The SQL engine is a deliberate subset: SELECT with FROM/JOIN (inner, left, cross)/WHERE/GROUP BY/HAVING/
  ORDER BY/LIMIT/OFFSET, CTEs, DISTINCT, common aggregates and a few scalar functions. Subqueries, UNION,
  window functions and `WITH RECURSIVE` return `parse_error` ("not supported by this mock").
- `row_estimate` values are planner-style numbers from the spec (orders = 48.21M) and intentionally differ
  from the ~16k physical rows generated, so cost warnings behave like production while tests stay fast.
- Physical rows are deterministic (`seed=42`); every assertion derives from the generated data rather than
  hard-coded counts, except the status frequency order, which was confirmed against the seed.


---

# v2 section: conformance run after spec promotion

Date: 2026-12-20. Spec under test: tools.md (v2, canonical). Harness: `mock_server_v2.py` (subclasses the v1 engine, layers the v2 contract) + `test_v2_acceptance.py` (the 40 normative acceptance tests from spec section 6).

## Results

| Suite | Run | Passed | Failed | Notes |
|---|---|---|---|---|
| `test_v2_acceptance` (v2, canonical) | 40 | **40** | 0 | all spec section-6 cases green |
| `test_e2e_regression` (added with v2.1) | 14 | **14** | 0 | replays the 8 eval writers' final SQL verbatim against the fixed engine; every stated figure re-checked against gold; gold re-computation confirms zero drift; the `GROUP BY 1` query form that hit the old bug now returns gold-matching rows with no repair loop |
| `test_hard_cases` (pre-commit stress, 2026-12-20) | 41 | **41** | 0 | 17 hard-semantics tests judged by cross-form equivalence or computed invariants (3-table joins, anti-joins, HAVING, BETWEEN, CTE equivalence, pagination reassembly, COUNT-col vs star, empty results, CASE bucketing); 18 adversarial contract tests (dialect traps with runnable repairs, gate ordering incl. nested deny-list, data-modifying CTE, static-NULL validate/execute split, ambiguity positions, budget, batch edges 20/21 + mixed verdicts, max_rows boundary at exactly-cap, validate/execute gate consistency over 8 bad queries, determinism across rebuilds, restricted/cross-schema permissions); 6 CASE-expression tests (partition, multi-branch, no-ELSE, nested, type/name inference, aggregate-in-HAVING) |
| `test_contracts` (v1 legacy) | 75 | 71 | 4 | 71 mock-behavior tests still pass (they exercise the v1 engine that v2 reuses); the 4 failures are spec-literal tests that parse the live tools.md, which is now v2 — expected after promotion, not a regression. The 2 former intentional spec-bug failures are among them: both bugs (missing `database` in execute examples; `timeout` outside the enum) are fixed in v2. |
| `test_redteam_regressions` (expert red-team, 2026-12-20) | 28 | **28** | 0 | one test per fixed red-team finding: 7 crash/hang/escape cases (fuzz P0-1..P0-6), 6 contract P0s (cross-join warn, quoted deny-list, permission templates, NaN/Infinity encoding, unqualified sequence, parenthesised SELECT), 9 wrong-data semantics fixes (literal coercion, division/modulo signs, CAST/ROUND rounding, date arithmetic, GROUP BY input-first, non-grouped column rejection, LIKE escape, NULLS FIRST/LAST), plus 6 no-regression guards and a whole-suite envelope-shape sweep |
| `test_harder` (harder round 2, 2026-12-20) | 31 | **31** | 0 | **differential oracle fuzz**: seeded random predicates (comparisons / BETWEEN / IN / NOT IN / IS NULL, ~200 generated assertions) and aggregates over random predicates checked against an independent Python recomputation on the server's own rows — including quoted-literal variants that force the coercion path; **harder equivalence chains**: 3-4-way cross-form queries (date range ≡ ::date cast ≡ DATE(); `= '500'` ≡ `= 500` ≡ IN ≡ BETWEEN; anti-join + distinct = total; CASE bucket ≡ filters; modulo partition vs Python; NULLS-order reversal; date−date ≡ range; LIKE-on-cast vs Python; SUM(CASE) ≡ COUNT filter; coercion inside JOIN ON); **contract combinations**: grouped-column rejection in HAVING/ORDER BY + 5 still-allowed shapes, 28-query envelope sweep (incl. every newly structured error path), one-directional validate→execute code consistency, budget counting through internal_error, row-cap cross join, deep nesting (50 ok / 400+ enveloped), LIKE linearity at 60 wildcards, tie-stable pagination reassembly, determinism minus duration |

Run: `python -m unittest test_v2_acceptance -v` from this directory.

## v2 ambiguities / inconsistencies found (2) — RESOLVED in spec v2.1 (2026-12-20)

Both inconsistencies were folded into the canonical spec (tools.md §7 "v2.1 errata" and design/tools-v2.md §8), so spec and suite now agree. The 40-test suite was re-run after the changes: still **40/40**.

1. **Spec test 3 vs. the next_offset rule.** Spec section 1 says "`next_offset` is `offset + limit` when more results exist, else `null`", and test 1 confirms null when `total_matches <= limit`. But the spec's own test 3 expected `next_offset: 50` at offset 25 with 40 matches — 50 > 40, so no more results exist and the rule says null. **Resolution:** the normative text won; test 3 in the spec now expects `null`.
2. **Spec test 37 vs. the function deny-list.** Test 24 (correctly) rejects `pg_sleep` at layer 6, but test 37's fixture ("query sleeps 200 ms server-side") read as if a sleeping query reaches the timeout layer — with the deny-list ordered before timeout (0.5 layers run in order), it cannot. The mock always resolved this by simulating the slow query with a `timeout_hook` on a slow-but-allowed query. **Resolution:** the spec fixture now prescribes exactly that vehicle (any slow-but-allowed query, e.g. a large aggregation).

## Engine fix shipped with v2.1 (2026-12-20)

The v1 engine bug where `GROUP BY <n>` / `ORDER BY <n>` positional references were treated as constant literals (collapsing `GROUP BY 1` into a single group) is fixed: positions now resolve to the nth select-list item per Postgres semantics, and out-of-range positions raise `parse_error` ("position n is not in the select list"). Verified: `SELECT category, COUNT(*) ... GROUP BY 1 ORDER BY 1` returns the six correct category groups (16/11/17/7/15/14, matching gold); `ORDER BY 2 DESC` sorts by the second item; acceptance test 31 (which uses `GROUP BY 1 ORDER BY 2 DESC`) passes on real engine semantics rather than by accident.

**Also added during the pre-commit stress run (hard cases, 2026-12-20):** the engine now parses and evaluates `CASE WHEN ... THEN ... [WHEN ...] [ELSE ...] END` (multi-branch, nested, no-ELSE → NULL, usable in SELECT/aggregate/HAVING and GROUP BY, with column name `case` and first-branch type inference). Rationale: the spec's dialect-error table maps MySQL `IF(a,b,c)` to `CASE WHEN a THEN b ELSE c END` as the `postgres_equivalent` — before this fix the tool's own recommended repair output could not parse, breaking the repair loop it exists to serve. The recommended equivalents for all four dialect traps are now asserted to actually run (test_b02).

## Expert red-team round (2026-12-20) — all P0/H findings fixed

Three independent expert subagents red-teamed the promoted v2.1 build (reports: `../redteam-fuzz.md`,
`../redteam-semantics.md`, `../redteam-contract.md`; probes deleted after each run). Findings: 62 uncaught
exception escapes and 3 hang classes (fuzz), 10 HIGH silent-wrong-data bugs (semantics), 7 P0 contract
drifts (contract). All are fixed; `test_redteam_regressions.py` (28 tests) pins every fix. Full stack after
the fixes: 40/40 + 14/14 + 41/41 + 28/28 + 71/75 (the same 4 documented spec-literal failures).

Engine fixes (mock_server.py):

- **Hangs/crashes:** the `type_name` paren-skip loop raises `parse_error` on end-of-stream instead of
  spinning; `LIKE` is a linear-time DP matcher with backslash escapes (immune to catastrophic
  backtracking); `RecursionError` and every other evaluator exception is caught at the v2 layer and
  returned as a structured envelope; `_exec_select` is wrapped (SqlError → mapped error, other →
  `internal_error`); the join hash path falls back to the nested loop when `ON` references one
  relation on both sides (no more `KeyError`); scalar functions check arity and argument types;
  `% 0`, unary minus on text and mixed-type sort no longer raise raw Python errors.
- **Wrong data (Postgres semantics):** unknown-typed string literals are coerced to the other
  operand's type in comparisons and `IN` (`id = '500'`, `created_at >= '2024-06-01'` — the silent-empty-results bug);
  integer `/` truncates toward zero and `%` takes the dividend's sign; `CAST(float AS int)` and `ROUND()`
  round half away from zero; `date ± integer` and `date - date` (→ integer days) work; `GROUP BY` resolves
  input columns before output aliases; non-grouped bare columns in the select list / HAVING / ORDER BY
  are rejected with the Postgres message; explicit `NULLS FIRST/LAST` in `ORDER BY` is honoured.

Contract-layer fixes (mock_server_v2.py):

- Cross joins / unjoined FROM lists no longer hit the v1 product guard: v2 sets `COST_GUARD_ROWS = inf`
  so `scan_rows_estimate` is the spec's sum (warn-level); a 20M-row materialisation cap (`ROW_CAP`)
  protects execution of absurd products with a clean `cost_guard` envelope instead of an OOM.
- Quoted function heads (`SELECT "pg_sleep"(1)`) are caught by the layer-6 deny-list regex and parse
  as functions (no more `AttributeError`); `permission_denied` is mapped to the spec template
  (`no permission to read '<relation>'` + `detail.relation`) for both table and schema grants;
  unqualified sequence names resolve to `unsupported_object`; `NaN`/`Infinity`/`-Infinity` encode as
  strings; `(SELECT 1)` returns `parse_error` ("subqueries are not supported") instead of a
  self-contradictory `not_select` hint; `INTO` inside a string literal no longer trips the gate.
- Every public method has a catch-all: `RecursionError` → `parse_error` "statement is too deeply nested",
  unexpected exceptions → `internal_error` envelope.

Known divergences kept (documented, PG errors where the mock returns NULL): division by zero → NULL
(both `/` and `%`); unary minus / operator type mismatches on text → NULL instead of an operator error;
validate/execute divergence for runtime-only failures (statically decidable ones — GROUP BY validity,
LIMIT literal type — now fail validation too). Full backlog of P1/P2 template drifts and M-level
semantics divergences remains in the three red-team reports.

## Harder round 2 (2026-12-20): differential oracle fuzz — no new defects

`test_harder.py` (31 tests) attacks the fixed build from a new angle: instead of gold files or
hand-computed expectations, ~200 randomly generated predicates and aggregates are executed via
`sql_execute` and recomputed independently in Python over the same rows (a true differential oracle,
seeded so the run is deterministic). Literals are deliberately emitted as quoted strings ~45% of the
time so the H1 coercion path is exercised under fuzz, and IN lists sometimes include NULL to pin
three-valued logic. The suite also adds 3-4-way equivalence chains, grouped-column contract shapes,
a 28-query envelope sweep over every newly structured error path, budget-through-internal_error,
row-cap, deep-nesting and tie-stable pagination checks. Result: 31/31, zero new defects — the red-team
fixes hold under randomized attack. Two initial test-side expectation bugs (LIKE '4%' also matches
ids 4/40-49; determinism check compared wall-clock `duration_ms`) were corrected — the engine was
right both times. Totals: **154/154** (40+14+41+28+31) + 71/75 legacy.

---

# Real-PostgreSQL conformance gate (2026-12-20)

The v2 contract was previously verified only against the pure-Python mock. This round builds a real
implementation and re-runs the identical test suite against **PostgreSQL 16.2** (embedded via
`pgserver`, psycopg2 driver) as the conformance gate.

## Harness

- `pg_server.py` — `PgNL2SQLServerV2`, same constructor signature and wire contract as the mock.
  The same fixture (schema, rows via `seed=42`, row estimates, comments, indexes, FKs, restricted
  `admin_audit`, sequences) is materialized in a fresh database per server instance.
- Real enforcement, not simulation:
  - **Parsing**: `PREPARE` (parse + analyze, no execution, no ACL check).
  - **Permissions**: `EXPLAIN (FORMAT JSON)` under a least-privilege role — PG enforces SELECT
    privileges (SQLSTATE 42501) before planning; `admin_audit` is genuinely ungranted and hidden
    from `db_list_tables` via `has_table_privilege`.
  - **Planner cost**: spec row estimates are installed as real `reltuples` with `relpages` set to
    the exact physical block count (Plan Rows = reltuples exactly; autovacuum disabled per table
    to preserve the override). `cost` is derived from the real EXPLAIN plan; the layer-2 warn
    template matches the spec text byte-for-byte (48,210,000 for `public.orders`).
  - **Execution**: `SET TRANSACTION READ ONLY`, `SET LOCAL statement_timeout`, `NO SCROLL CURSOR`
    with `FETCH FORWARD max_rows+1` (fetch-one-more truncation semantics).
  - **Catalogs**: information-schema-style visibility, sequence detection, PK/FK/indexes from
    `pg_constraint`/`pg_index`, samples and distinct counts from real GROUP BY queries.
  - **Errors**: real SQLSTATE mapping (42501/42P01/42703/42702/42883/57014/42601) with PG's
    `statement_position` converted to the contract's 1-based offset (wrapper-prefix subtraction,
    qualified-column advancement).
- `test_pg_conformance.py` — monkey-patches the acceptance + e2e suites' server factory so all
  54 tests (40 normative + 14 e2e) construct the PostgreSQL server instead of the mock. The
  shared plain fixture is cached; stateful fixtures (budget, cost block, extra tables) get a
  fresh instance per test so no state leaks.

## Results

| Suite | Run | Passed | Notes |
|---|---|---|---|
| `test_pg_conformance` (40 acceptance tests on real PG) | 40 | **40** | the stated conformance gate |
| `test_pg_conformance` (14 e2e tests on real PG) | 14 | **14** | after the mock-typing fix below |
| Full mock stack (unchanged suites) | 154 | **154** | 40+14+41+28+31, all green |

## Divergences found and fixed

All initial e2e failures (4) traced to one root cause: **the mock's aggregate typing was an
approximation, PG is exact.** Real PG: `SUM(integer) → bigint` (int values), `SUM(bigint) →
numeric`, `MIN/MAX → input type`, `AVG(integer) → numeric`. The mock typed all of
`SUM/AVG/MIN/MAX` as `"numeric"` and formatted `".2f"` strings. Decision: PG is the reference;
the mock was fixed to PG-accurate result types (`mock_server_v2._expr_type`, plus a bin-node
promotion branch so `SUM(oi.quantity * oi.unit_price_cents)` → `bigint`), `test_6b` now expects
the integer `19234445`, and `gold.json` was regenerated. One message drifted from PG's exact
wording and was aligned: out-of-range `GROUP BY <n>` now says "GROUP BY position n is not in
select list" (PG 16 text), with the shared assertion updated to the common substring.

The evaluator's *values* were already PG-accurate (integer division truncates toward zero, `%`
takes the dividend's sign, `CAST`/`ROUND` round half away from zero) — only type labels changed.

Remaining known divergences (documented, mock-side, P2): PG returns full-precision `Decimal`
strings for `AVG`/`SUM(bigint)` while the mock emits `".2f"`; plus the previously documented
NULL-on-error divergences (division by zero, operator type mismatch).

---

# Operational-readiness round (2026-12-20): expert review, hardening, MCP transport

Three parallel expert reviews (real-PG robustness, mock/PG duplication & hygiene,
operational architecture) produced 13 P0/P1 findings; all P0s and the substantive P1s are
fixed and pinned by new tests. The suite is now runnable as an actual MCP server.

## Findings fixed (pg_server.py)

| # | Severity | Finding | Fix |
|---|---|---|---|
| 1 | P0 | Fixed shared data dir `%TEMP%\nl2sql_pgserver`: a second process would purge the first's live gate databases (DROP ... WITH FORCE) and stop its postmaster at exit. | Per-process data dir `nl2sql_pgserver_<pid>`; `cleanup_mode="delete"` removes it at exit; predecessors' stale dirs pruned at boot (>1 h old, postmaster not running, Windows pid-liveness via ctypes); purge scoped to the private postmaster. |
| 2 | P0 | One psycopg2 session, no serialization: concurrent tool calls would interleave transactions/result sets. | `threading.Lock` around all four tools + `close()`. |
| 3 | P1 | `db_list_tables` / `db_describe_table` had no catch-all: a dead connection escaped the envelope as a raw OperationalError. | Public wrappers (lock + catch-all); `unavailable` envelope for connection-class failures. |
| 4 | P1 | Connection drops mapped to `parse_error` ("syntax error near ''") — wrong code, misleading advice; no recovery in long-lived processes. | SQLSTATE 08xxx/53300/57P01/57P02/57P03/40001 + client link errors → `unavailable` (spec section 0.6 row); `_catalog`/`_pg_try` reconnect once and retry; statement timeouts (QueryCanceled/57014) are never connection-class. Pinned by killing the backend mid-session (`pg_terminate_backend`) in test_pg_robustness.py. |
| 5 | P1 | `__init__` failure after CREATE DATABASE leaked the gate DB + role forever. | `_create_database` drops its own pair on any failure before re-raising. |
| 6 | P2 | Double budget charge when encoding failed after a successful fetch. | Single-charge `_bump()` flag; wrapper only charges if the impl never did. |
| 7 | P2 | Role-purge prefix built by string surgery (`prefix.replace("gate_","u")`). | Explicit `"nl2sql_u%"` constant. |
| 8 | P1 | `functions_called` (pg) reported type modifiers as function calls — `CAST(x AS numeric(12,2))` listed `numeric`. | Type names excluded; mock/PG agree. |

## Divergence / drift cleanup

- **`shared_gates()` in mock_server_v2.py**: contract layers 2–6 (the read-only security
  gates) previously existed as two verbatim copies (mock + PG). One implementation now serves
  both backends; the security layer can no longer drift. Same for the byte-pinned cost
  warning (`cost_warning_text()`).
- Dialect-error hint fallback aligned (`_FUNC_HINTS.get(u, "rewrite using PostgreSQL
  syntax")` — the mock's fallback text).
- Dead code removed: `difflib` import + unused `Table/Column/ForeignKey/_tokenize/...`
  imports (mock_server_v2), `_IDENT_RE` and the unused `qualified` property (pg_server).

## New capabilities

- **`dsn` mode** (production): `PgNL2SQLServerV2(dsn=...)` connects to an existing
  PostgreSQL database instead of the embedded fixture — no fixture, no gate objects,
  `close()` drops nothing. All read-only enforcement still applies (READ-ONLY transaction,
  statement timeout, PREPARE/EXPLAIN gates).
- **`mcp_server.py`**: dependency-free stdio JSON-RPC 2.0 MCP server exposing the four
  tools. Lazy backend construction (tools/list answers even if the DB is down), envelope
  returned verbatim as `content[0].text` with `isError = not ok`, one JSON log line per call
  on stderr (never rows), clean EOF shutdown, full env-var configuration
  (`NL2SQL_BACKEND`, `NL2SQL_PG_DSN`, `NL2SQL_DATABASE_ID`, thresholds, budget, log level).

## New tests and the gate

- `test_mcp_transport.py` (11): initialize handshake, notification silence, tools/list
  schemas, all four tools end-to-end through the real subprocess transport, tool errors as
  results (not protocol errors), batch validate, unknown method (-32601), malformed JSON
  (-32700), clean EOF exit 0, stderr log-line shape.
- `test_pg_robustness.py` (6): dsn mode (list + execute + nothing-dropped-on-close),
  connection-drop recovery for execute/list/describe, `unavailable` classifier table
  (QueryCanceled excluded).
- `run_tests.ps1`: the single acceptance-gate command — 154 mock + 54 real-PG
  conformance + 6 robustness + 11 transport = **225/225 green** (~4-5 min), non-zero exit
  on first failure; `-Legacy` adds the 75 v1 tests (4 documented failures by design).
- `README.md` (operator guide: run modes, env vars, safety model, gate) and
  `requirements.txt` added; regenerable `__pycache__` and the obsolete shared pgserver dir
  removed.

## Accepted residual risk (documented, not fixed)

- `ANALYZE`/`VACUUM`/restore on a gate database would reset the reltuples override and
  silently deflate cost estimates (P2; fixture databases are throwaway and short-lived).
- `FETCH FORWARD max_rows+1` materializes rows before the 200-column check and value
  encoding (P2; bounded by max_rows and 2 000-char value truncation).
- Mock-side AVG/`SUM(bigint)` `".2f"` encoding vs PG full-precision Decimal strings (P2,
  pinned in the earlier PG section).

## Mock limitations (documented, not spec contradictions)

- The inherited v1 engine does not parse `WITH RECURSIVE`, subqueries, or set operations, and rejects `TABLE t` / `VALUES (1)` leaf forms that v2 accepts. None of the 40 acceptance tests exercise them.
- `catalog_unavailable`, `unavailable`, and `result_too_large` have no mock trigger path; `internal_error` now has one (the catch-all wrappers). `too_many_columns` (>200 columns) is implemented.
- Error `message`/`hint` templates are approximated where the v2 table gives templates; codes, `detail` fields, positions, and the envelope are exact. The P1/P2 template drifts found by the contract auditor are listed in `../redteam-contract.md` and remain open.
- Cross joins / unjoined FROM lists are never blocked (spec: `cost.level "warn"`); execution is protected by a 20M materialised-row cap that raises a clean `cost_guard`.
