# Red-team contract audit: `mock_server_v2.py` vs tools.md v2.1

> **RESOLUTION 2026-12-20:** all 7 P0 findings fixed and pinned by
> `test/test_redteam_regressions.py`. P0-1 cross join now warn-level with
> summed `scan_rows_estimate` (v1 product guard disabled for v2; 20M
> materialisation-row cap protects execution), P0-2 quoted deny-listed
> functions, P0-3 permission_denied spec templates (table + schema),
> P0-4 NaN/Infinity string encoding, P0-5 unqualified sequences →
> unsupported_object, P0-6 HAVING-alias left as-is (verified: PG rejects it
> too — the original P0-6 expectation was wrong), P0-7 parenthesised SELECT →
> clean parse_error. All 14 P1 template/detail drifts and the P2s remain open
> (see backlog in report.md). Full stack after fixes:
> 40/40 + 14/14 + 41/41 + 28/28 + 71/75 legacy.

Scope: contract surface the 40 acceptance tests + 41 hard-case + 14 e2e tests do not pin.
 Every finding was reproduced with throwaway probes against `MockNL2SQLServerV2` (deleted after the run). Spec quotes are from `~/.catpaw/skills/nl2sql/references/tools.md`.

Legend: **P0** = agent would be misled (wrong code / wrong semantics / crash); **P1** = template or detail drift; **P2** = cosmetic. Items marked *limitation* are documented in `report.md` §"Mock limitations".

---

## P0 — contract violations

### P0-1. Cross join (and any unjoined FROM list) is blocked as `cost_guard` with v1 text and empty detail
- Spec §3: "`level: "warn"` iff ... the plan contains a cross-join without a join predicate". `cost_guard` fires only "iff `cost_scan_rows_block` is set and `scan_rows_estimate > cost_scan_rows_block`" (default `null`).
- Spec §5: "`scan_rows_estimate = Σ rows(n)` over `scan_nodes`" — a sum, never a product.
- Repro: `sql_validate(query="SELECT 1 FROM public.products a CROSS JOIN public.products b")`
- Actual: `ok: false`, `code: "cost_guard"`, message `"estimated 7.1B rows scanned exceeds the 1.0B cost guard"`, `detail: {}`. Same on `sql_execute`.
- Expected: `ok: true`, `cost.level: "warn"`, `scan_rows_estimate: 168000` (84000 + 84000), detail per §5.
- Cause: v1 `_bind` raises its own `cost_guard` (product of components vs 1e9) inside `_plan`, before the v2 cost model runs; `_v2_error` then passes the v1 message through with `cost_detail` absent. Also fires for `FROM a, b` and `JOIN ... ON TRUE`. Not in the documented limitation list.

### P0-2. Quoted deny-listed function bypasses layer 6 and crashes with no envelope
- Spec §0.3: "Every tool returns one JSON object"; §0.5 layer 6: "any function call not in the configured allow-list is rejected".
- Repro: `sql_validate(query='SELECT "pg_sleep"(1)')` or `sql_execute(...)`.
- Actual: unhandled `AttributeError: 'NoneType' object has no attribute 'lower'` (raised in v1 `_check_expr`; no JSON at all).
- Expected: `function_not_allowed`, `detail.function: "pg_sleep"`.
- Cause: the layer-6 regex `([A-Za-z_][\w]*)\s*\(` does not see a quoted identifier; the tokenizer then yields `name=None` for a qident function.

### P0-3. `permission_denied` returns raw driver text and empty `detail` (both tools)
- Spec §3/§4 table: `permission_denied` → message `no permission to read '<relation>'`, hint `do not use this relation`, `detail: relation`. §0.4: message "is never a raw libpq/psycopg string".
- Repro: `sql_validate(query="SELECT * FROM public.admin_audit")`.
- Actual: message `"permission denied for table public.admin_audit"`, hint `"this table has no SELECT grant on the read-only connection"`, `detail: {}`. For `pg_catalog.pg_tables`: `"permission denied for schema pg_catalog"`, hint `"only the public schema is readable"`.
- Expected: `no permission to read 'public.admin_audit'` / `do not use this relation` / `{"relation": "public.admin_audit"}`.
- `db_describe_table` gets this right (D10) — the two tools disagree on the same relation.

### P0-4. `NaN`/`Infinity` float values are emitted as bare JSON `NaN`/`Infinity`
- Spec §4: "NaN/Infinity as the strings `"NaN"`, `"Infinity"`, `"-Infinity"`".
- Repro: a `double precision` column holding `float('nan')`; `json.dumps(rows, allow_nan=False)` raises.
- Actual: `[[1.5, NaN, Infinity, -Infinity, "9007199254740993"]]` — not valid JSON; a strict MCP client will reject the whole response.
- Expected: `[[1.5, "NaN", "Infinity", "-Infinity", "9007199254740993"]]`.

### P0-5. Unqualified sequence resolves as `unknown_table`, not `unsupported_object`
- Spec §2: `unsupported_object` when "name exists but is not a table/view (sequence, function…)"; §0.2 says unqualified names resolve against the search path.
- Repro: `db_describe_table("orders_seq")` (fixture has `public.orders_seq`).
- Actual: `unknown_table`, message `table 'orders_seq' does not exist`, `candidates: []`.
- Expected: `unsupported_object`, `'public.orders_seq' is a sequence, not a table`, `detail.object_type: "sequence"`. Only the fully qualified spelling works (acceptance test 15 uses that). Functions are never recognised as objects (`public.lower` → `unknown_table`).

### P0-6. `HAVING <alias>` is rejected as `unknown_column` with a misleading candidate
- Spec §0.4: hint "tells the model the one change most likely to fix the statement"; Postgres accepts output aliases in `HAVING`.
- Repro: `SELECT status, COUNT(*) AS n FROM public.orders GROUP BY status HAVING n > 100`.
- Actual: `unknown_column`, `column: "n"`, `hint: "use one of ['id'] or call db_describe_table on 'public.orders'"`, `candidates: ["id"]`.
- Expected: `ok: true` (the engine already resolves aliases in `ORDER BY` and `GROUP BY`). The candidate `id` is edit-distance noise on a 1-char name; following the hint produces a wrong query.

### P0-7. Parenthesised SELECT is rejected as `not_select` with `statement_type: "SELECT"`
- Spec §0.5 layer 5: root may be a `SELECT`; `(SELECT 1)` is a SELECT.
- Repro: `sql_validate(query="(SELECT 1)")`.
- Actual: `not_select`, hint `"remove the SELECT statement; this connection is read-only"`.
- Expected: `ok: true`. The hint is self-contradictory. Cause: `_gates` first-word regex matches nothing after `(`, then v1 `_plan` sees token `(` as first token.

---

## P1 — template / detail drift

### P1-1. `parse_error`: `expected_tokens` is always `[]` and `near_token` is often `""`
- Spec §0.6: `parse_error` → `expected_tokens: string[] (≤ 5)`, `near_token: string`; hint template `"fix syntax at the marked position; expected one of: <expected_tokens>"`.
- Repro: `SELECT FROM` → actually returns `unknown_column` for `from` (reserved word treated as a column, position 8). `SELECT [id] FROM t LIMIT 5, 10` style misses: `SELECT 1 LIMIT 'x'` passes validation. `-- nothing` → `parse_error` "empty statement" (should be `empty_statement` per §0.5 layer 4).
- Hint never contains the `expected one of:` clause. For "position 3 is not in the select list" the hint is `fix syntax at the marked position` with `position: null`.

### P1-2. `dialect_error` pattern table is partially implemented; wrong `feature` text
- Spec §3 table lists 10 patterns with fixed `postgres_equivalent` strings (e.g. `` `col` `` → `double-quoted identifiers "col"`; `IFNULL(a, b)` → `COALESCE(a, b)`; `IF(a,b,c)` → `CASE WHEN a THEN b ELSE c END`; `DATEDIFF` → `date subtraction with INTERVAL`; `DATE_SUB`/`DATE_ADD` → `<date> ± INTERVAL '<n> <unit>'`; `===` → `=`).
- Actual: `IF(...)` → `unknown_function` (not `dialect_error`); `===` → `parse_error near '='`; `DATE_ADD` → `parse_error`. Backtick/bracket/TOP/LIMIT-x,y/IFNULL/DATEDIFF are `dialect_error` but `detail.feature` is the whole v1 sentence (`"backtick quoting is MySQL syntax"`) and `postgres_equivalent` is the v1 hint (`quote identifiers with double quotes ("col")`, `use COALESCE`), not the spec strings. `AUTO_INCREMENT` is not detected.

### P1-3. `unknown_function`: `signature` is always `name()` and `candidates` always `[]`
- Spec §0.6: `function`, `signature`, `candidates`; hint `"use <candidates> or cast arguments to the expected types"`; §0.6 rule "If nothing is within distance 2, the array is empty and the hint says so explicitly".
- Actual: `signature: "coun()"` (no arg types), `candidates: []`, hint `"use a supported function or cast arguments"` — never names the empty set, and `coun` → `count` is distance 1 yet not proposed.

### P1-4. `ambiguous_column`: `relations` and `positions` always empty; hint has a literal placeholder
- Spec §0.6/§3: `relations: string[]`, `positions: int[]`; "for `ambiguous_column`, all occurrences in `detail.positions`"; hint `"qualify it as <relation>.<column>"`.
- Actual: `detail: {"column": "id", "relations": [], "positions": []}`, hint `"qualify it as <relation>.id"` — the placeholder is emitted verbatim. (Test suite checks the empty positions only for the static-NULL rule.)

### P1-5. `cost_guard` hint says "largest scanned table" instead of naming it
- Spec §3/§5: hint `"add a predicate on <largest_scan_table> (e.g. a date range) or aggregate"`.
- Actual: `"add a predicate on the largest scanned table (e.g. a date range) or aggregate"`. Message and detail are correct when the v2 threshold fires (`cost_scan_rows_block` set).

### P1-6. `invalid_argument` for batch arity uses the wrong message/detail
- Spec §3: neither/both/0/>20 → message `provide either query or queries (1–20 items)`, `detail.argument`.
- Actual for `queries=[]`, 21 items, or non-list: message `"queries must be a list of 1 to 20 strings"`, `detail.argument: "queries"`. Also `1–20` is rendered `1-20` (en dash dropped, cosmetic).

### P1-7. `invalid_argument` templates not in the spec's fixed wording
- `db_list_tables` keyword > 100: spec table gives only the `limit` template explicitly, but the row covers keyword too. Actual `"argument 'keyword' must be between 1 and 100 characters"` / `"shorten the keyword"` — different pattern from `'limit' must be between 1 and 25` / `set limit to 25 or less`. Also `min: 1` while an empty keyword is accepted as absent.
- `db_describe_table` with a 257-char name → `"argument 'table' is required"` (it was provided; just overlong).
- `db_describe_table` bad `format` → `"argument 'format' must be 'full' or 'compact'"` / `"use 'full' or 'compact'"`; spec row: `"argument 'table' is required"` / `"pass a table name from db_list_tables"`, `detail.argument: "format"`. Spec's own template is odd here; implementation is arguably better — flag as spec-vs-mock mismatch to resolve.

### P1-8. `not_select` position is `null` when the verb follows a comment; `SELECT INTO`/`FOR UPDATE` never carry position
- Spec §0.4: position "points at the start of the offending token … `null` when the error has no location".
- Repro: `/* hi */ DELETE FROM public.orders` → `position: null` (the `_gates` first-word regex requires the verb at offset 0 after whitespace only). `SELECT * INTO x FROM y` and `FOR UPDATE` → `position: null`.
- Also `SELECT 'into' AS x` is rejected as `SELECT INTO` (regex `\bINTO\b` hits inside a string literal); `SELECT * FROM public.orders INTO_TMP` likewise.

### P1-9. `db_describe_table`: case-variant and quoted names echo with quotes / candidates for a different-cased name
- Spec §0.2: "Casing variations do not match: `Orders` does not resolve to `orders`".
- Actual: `Orders` → `unknown_table` with `candidates: ["public.orders"]` (edit distance ≤ 2 is case-insensitive here). `"Orders"` → message `table '"Orders"' does not exist` (quotes kept in the echoed name), `table: "\"Orders\""`. `public.contry` echoes the user's spelling rather than the canonical `schema.table` form, and unqualified `contry` echoes as `contry` (spec example: `table 'public.contry' does not exist`).

### P1-10. `unknown_schema` / `unknown_table` candidates never populated
- Spec §1/§2 list `candidates` for both. Actual: always `[]` (`schema: "stagin"` with `staging` present → `[]`; `public.usrs` does yield `["public.users"]`, so the column/table path works but the schema path does not).

### P1-11. `db_list_tables` without keyword emits `match: null`
- Spec §1: `match` is `"table"`, `"column"`, or `"description"` — the field is defined only for keyword mode, but the response includes it as `null`, which a strict schema will reject. Either omit the key or document `null`.

### P1-12. `row_estimate = -1` is returned as `-1`, not `null`
- Spec §1: "`reltuples = -1` (never analyzed) is reported as `null`"; no-keyword ordering "nulls last".
- Actual: `-1` is emitted and sorts last only by accident (numeric). Describe-table `row_estimate` has the same issue.

### P1-13. `column_types` for scalar functions is `text`
- Spec §4: "`column_types` are `format_type()` of each output column, aligned".
- Actual: `DATE(created_at)` → `text` (value is `YYYY-MM-DD`), `ROUND(x, 2)` → `text`, `LOWER(s)` → `text` (fine), `AVG(double)` → `numeric` (Postgres gives `double precision`), `x || 's'` → `text` (fine). Values are encoded correctly; only the type label is wrong.

### P1-14. `sql_execute` timeout path: `statement_timeout_ms` halving is not visible in validate
- Spec §0.5 layer 7: EXPLAIN uses `statement_timeout_ms / 2`; §3 `timeout` → message `validation exceeded <timeout_ms> ms`, detail `timeout_ms`.
- Actual: the v2 `timeout_hook` is only consulted in `sql_execute`; `sql_validate` has no timeout path at all (`_v2_error` has a `timeout` branch that is unreachable). *Limitation* for the trigger, but the contract expects `timeout_ms: 5000` for validate and `10000` for execute from the same config.

---

## P2 — cosmetic / minor

- `SELECT 1;;` → `statement_text: "SELECT 1;"` (one semicolon stripped per §0.7 — conformant).
- `db_describe_table` 3-part name `a.b.c` → `"argument 'table' must be 'schema.table' or 'table'"` (spec: `'table' is required`). Extra wording, harmless.
- `sql_validate(queries=[..., 5])` (non-string item) yields a per-item `invalid_argument`; spec ambiguous, acceptable.
- Batch of 20 × 19993-char queries accepted (per-item limit only; spec has no aggregate cap).
- `budget_exceeded` message renders `"query budget of 1 statements reached"` (plural always); matches spec template.

---

## Verified conformant (no finding)

- Envelope: every probed failure returns exactly `database, dialect, ok, error`; `ok: true` never carries `error`.
- Budget: failed executes (gate, parse, `query_too_long`) all count; `sql_validate` never counts; check runs after `max_rows` validation and before gates — matches §4 "success **and** failure… The check runs before the statement is sent".
- Cost thresholds: `warn`/`block` are strictly `>` (scan == threshold → `ok`/`warn`, not block). `cost_guard` message and detail match §5 when the v2 threshold fires. `scan_rows_estimate` is a sum for joins; CTE scans report the CTE name as `largest_scan_table` (allowed by §5).
- Batch parity: `results[i]` equals single-mode output minus envelope for ok, `unknown_table`, `dialect_error`, and static-NULL items; top-level keys `database, dialect, ok, results`; 20 items accepted, 21 rejected.
- Value encoding: `numeric` → string with 2 decimals; `bigint > 2^53` → string; `float` → number; `date` → `YYYY-MM-DD`; `timestamp` → ISO 8601; `null` → `null`; `bool` → `true/false`. Cell cap: exactly 2000 chars untouched; 2001 → 2014 chars with `...[truncated]` suffix. `too_many_columns` at 201 columns (verified 244) with `column_count` detail.
- `statement_text` normalisation identical across `sql_execute` echoes and `_normalize`; leading whitespace preserved per §0.7 (only trailing strip).
- `db_describe_table`: ambiguous path returns all qualified candidates (2- and 3-way, including restricted other-schema); `compact` field set exactly `name,type,nullable,sample_values,distinct_estimate,is_enum_like` and omits `description,foreign_keys,indexes`; `include_samples=false` keeps `distinct_estimate`/`is_enum_like`; distinct 200 → sampled, 201 → `null`; `is_enum_like` consistent with `distinct_estimate <= 200`; sample order is most-frequent-first; `distinct_estimate: null` on empty tables.
- `db_list_tables`: multi-token AND across tokens / OR across fields (verified token-in-column-of-A + token-in-name-of-B does **not** match either table alone); tier ordering name > column > description; `next_offset` null when `offset+limit >= total`; `limit=1` → `next_offset: 1`; offset beyond total → empty page, `next_offset: null`; 100-char keyword accepted, 101 rejected (after trim); `%` literal → `no_match`; restricted tables hidden even under a schema filter.
- `sql_validate` length gate: 20000 chars accepted, 20001 → `query_too_long` with `max_length` detail; NUL byte → rejected (as `parse_error`, see note).
- Static `= NULL` rule: validate-only, `invalid_literal`, `positions` populated, execute accepts the same query.
- `statement_type` detail for `DELETE/UPDATE/INSERT/EXPLAIN/VALUES/TABLE` and data-modifying CTE (CTE case carries position).
- Validate/execute error parity on `unknown_column`, `unknown_table`, `dialect_error`, `ambiguous_column` (identical error objects).

## Documented limitations confirmed (not deviations)
- `TABLE t`, `VALUES (1)`, `UNION`, subqueries, `WITH RECURSIVE` → `parse_error`/`not_select` instead of accepted.
- No trigger path for `catalog_unavailable`, `unavailable`, `internal_error`, `result_too_large`, `type_mismatch`, `invalid_literal` (driver path), `numeric_out_of_range`, `unknown_parameter` (`$1` → `parse_error near '$'`), `unknown_object`. A single row > 10 MB is silently cell-capped to 2014 chars rather than raising `result_too_large`.
- 2 MB payload cap / row shedding / `truncation_reason` not implemented (3 MB result returned whole; `truncated: false` with `max_rows: 5000`).
- Spec-vs-mock ambiguity for the designer: `type_mismatch`-class inputs (`WHERE status > 5`, `id = 'abc'`, `'abc'::integer`) pass validation and only fail (or not at all) at execute; §0.5's "validate guarantees layers 1–6" is about gates, not literals, and the mock's dynamic typing makes 42804/22P02 unreachable without a real type checker.
