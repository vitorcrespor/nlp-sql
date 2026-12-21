# Adversarial design review: nl2sql v1 tool contracts

- **Reviewer role:** JUDGE (independent, blind). Reviewed only the v1 spec `references/tools.md` with `SKILL.md` as optional context. Nothing under `design/` or `test/` was read.
- **Method:** code-review-expert dimensions (correctness, security, maintainability, performance) applied to a design document; severity ladder Blocking / Suggestion / Nit mapped to P0 / P1 / P2 / P3; security-scan checklist (injection, privilege escalation, secret exposure) applied to the JSON contracts instead of code.
- **Spec under review:** `~/.catpaw/skills/nl2sql/references/tools.md` (line numbers below refer to this file).
- **Target it is graded against:** SQL executability >= 99.5% driven by a small fine-tuned model in a generate-k -> validate -> rerank loop; one-shot repair from structured error codes; cost discipline; near-zero fabrication.

---

## 1. Rubric scores (0-5)

| # | Dimension | Score | One-line justification |
|---|-----------|:-----:|------------------------|
| 1 | Implementability unambiguity | **2** | The response shapes are clear, but at least ten behaviours are undefined (non-SELECT detection, relevance ranking, cardinality threshold, sample-value source, truncation mechanism, cost thresholds, execute error codes, identifier resolution, budget accounting, numeric serialization); two engineers would ship divergent tools. |
| 2 | Safety | **2** | Right intent (read-only, config-held credentials, shared guard, timeout, row cap) but the write guard is a single undefined lexical check, SELECT-reachable side-effect functions are ignored, the read-only guarantee is an "or", and `sample_values` reads data outside the declared data-touching tool. |
| 3 | Agent ergonomics | **2** | The `{code, message, hint, position}` envelope is the right idea, but six coarse codes cannot drive one-shot repair, `sql_execute` has no defined codes at all, and the parity promise on line 106 is false, so the model's mental model of "validate ok => executes" is wrong. |
| 4 | Failure-mode completeness | **1** | Two of four tools have no error contract; no DB-down, table-not-found, ambiguous-table, budget-exhausted, or empty-input behaviour; no value serialization rules (big numerics, NaN/Infinity, timestamptz, NULL, bytea). |
| 5 | Cost control | **2** | Timeout, `max_rows`, `row_estimate`, and the advisory warning are good primitives, but the budget is "optional", `sql_execute` has no cost guard, `sql_validate`/`db_describe_table` have no timeout, and `sample_values` may be an unbounded scan in disguise. |
| 6 | Internal consistency | **2** | Four direct contradictions: `cost_guard` is both an error code (L75) and advisory (L76); "share the same database identifier in responses" (L5) vs. its absence on validate/execute; "the only tool that touches data" (L80) vs. `sample_values` frequency counting (L51); "validation cannot pass what execution would reject" (L106) vs. timeout existing only at execute (L99). |

**Total: 11 / 30.**

---

## 2. Ranked defects

Severity key: **P0** blocks the 99.5% executability goal or is a safety hole; **P1** will cause wrong/costly behaviour in production or makes two engineers diverge on a safety-relevant path; **P2** degrades quality or ergonomics; **P3** nit.

### P0-1. The "non-SELECT" guard is not defined at the parser level (L74, L101)

**What breaks.** Both executability and safety, depending on which naive implementation an engineer picks.

**Why.** "Rejects non-SELECT" says nothing about *how* the statement type is determined. Postgres statements that are semantically SELECTs do not all start with `SELECT`, and statements that start with `WITH` can perform writes.

**Triggering scenarios.**
- *False reject (executability collapse).* The fine-tuned model emits its most common analytical shape: `WITH paid AS (SELECT ... ) SELECT ...`. A lexical `^SELECT` guard returns `not_select` for every CTE candidate. The same happens for a leading `-- comment`, for `(SELECT ...) UNION (SELECT ...)`, for `TABLE orders`, and for a trailing `;`.
- *False accept (write path).* `WITH x AS (DELETE FROM orders WHERE id = 1 RETURNING *) SELECT * FROM x` passes any `^(SELECT|WITH)` rule. The only thing left to stop it is the database being read-only, and L5 explicitly allows a deployment protected by nothing more than "SELECT-only grants" (which a reused application role often exceeds).

**Fix sketch.** Define the guard as an AST check (libpg_query / pg_query at the server's major version): exactly one statement; the top-level statement is a `SelectStmt` (after desugaring `TABLE`/`VALUES`); no CTE whose body is a `ModifyStmt`; no `SELECT INTO`; no `FOR UPDATE/SHARE`; then a function denylist (P1-2). Run every validate/execute inside `BEGIN READ ONLY` as defence in depth. Specify code precedence: `parse_error` > `multiple_statements` > `not_select` > `forbidden_function` > `permission_denied` > `cost_guard`.

### P0-2. Error taxonomy is too coarse for one-shot repair, and `sql_execute` has none (L75, L94-96)

**What breaks.** The repair loop's core input.

**Why.** `parse_error` bundles SQLSTATE 42601 (syntax) with 42703 (undefined column), 42P01 (undefined table), 42883 (undefined function), 42803 (grouping error), 42804 (datatype mismatch), 42702 (ambiguous column), 42846 (cannot cast), and every 22xxx input/format error. Each needs a *different* repair: look up a did-you-mean, add `GROUP BY`, cast, re-tokenize. A small model that is told `parse_error` for all of them cannot choose the action from the code, so it falls back to `message`, which is the raw driver string the spec says the agent should not be repairing against. `sql_execute` documents exactly one code (`timeout`), which is not even in the enum, and says only "never a raw driver string" without saying what replaces it.

**Triggering scenario.** Candidate: `SELECT user_id, count(*) FROM orders`. Postgres returns 42803 "column orders.user_id must appear in the GROUP BY clause". Spec: `code: "parse_error"`, `hint` undefined. A model trained on codes applies a *syntax* repair (re-tokenizes the same SQL) instead of adding `GROUP BY`; repair fails; the candidate is lost. Across a test set this is a systematic miss, not a tail case.

**Fix sketch.** One shared enum for both tools, with `sqlstate` carried alongside: `syntax_error(42601)`, `undefined_column(42703)`, `ambiguous_column(42702)`, `undefined_table(42P01)`, `undefined_function(42883)`, `grouping_error(42803)`, `datatype_mismatch(42804)`, `type_error(22xxx)`, `not_select`, `multiple_statements`, `forbidden_function`, `permission_denied`, `timeout(57014)`, `cancelled`, `runtime_error`, `cost_guard`, `budget_exceeded`, `internal_error`. Define `hint` as nullable with a stated generation rule (Levenshtein over columns/tables the agent has already described). Define `position` as the 1-based character offset into the query exactly as received (no trimming, no wrapping). Define `message` as the Postgres primary message only (never DETAIL/HINT/CONTEXT dumps).

### P0-3. Validate is not a parity gate for execute, and the spec claims it is (L57, L99, L106)

**What breaks.** The generate-k -> validate -> rerank pipeline treats validation as the executability gate. It is not one.

**Why.** `EXPLAIN` without `ANALYZE` does not execute, so every data-dependent failure passes validation: division by zero (22012), numeric overflow (22003), cast failures on dirty rows (22P02/22007), interval overflow, timeouts, function/sequence permission errors. Line 106 promises "validation cannot pass what execution would reject", which is true only for the read-only guard. A reranker built on that promise selects candidates that fail at execute, and the spec defines no fallback.

**Triggering scenario.** Five candidates validate `ok: true`. Reranker ranks #1 first: `SELECT SUM(a) / SUM(b) ...`. Execute hits division by zero because `b` sums to 0 for the requested window. The spec has no code for this, no rule that the loop advances to candidate #2, and no statement that the reranker should keep an ordered list of validated candidates rather than a single winner.

**Fix sketch.** (a) `sql_execute` returns the same enum (P0-2). (b) State the pipeline contract: reranker emits an ordered list of all `ok: true` candidates; an execute failure with a repairable code gets one repair, a non-repairable code (`timeout` after repair, `permission_denied`, `runtime_error`) advances to the next candidate; (c) say explicitly that validation is a *static* gate; (d) measure executability at `sql_execute` in the comparison protocol, not at `sql_validate`.

### P1-1. Cost guard is advisory in validate, absent in execute, and self-contradictory (L66, L75, L76, L106-107)

**What breaks.** Cost discipline.

**Why.** `cost_guard` appears as a validation error code (implies `ok: false`) while `cost.warning` is described as advisory (`ok: true`). No threshold is defined. Nothing forces validate before execute, and execute has no cost check at all. The budget that would bound the damage is "optional".

**Trigger.** An agent (or a model fine-tuned to skip the extra round trip) calls `sql_execute` directly with `SELECT * FROM events` (48M rows). 10 s server-side timeout, repeated for every repair attempt; with no budget, unbounded.

**Fix.** Hard `cost_guard` in *both* tools with a stated rule (e.g. estimated total rows > 10M or any seq scan on a table with `row_estimate` > 1M without a limiting predicate), `warning` promoted to `level: info | warn | block`, per-table seq-scan flags in `cost`, and `remaining_budget` in every response.

### P1-2. SELECT-reachable side-effect functions are not addressed (L74, L101)

**What breaks.** "Read-only" at the statement-type level does not mean side-effect-free.

**Why.** Postgres exposes state-changing functions through plain `SELECT`: `pg_terminate_backend` / `pg_cancel_backend` (permitted on same-role sessions, which is exactly how a shared harness role works), `set_config` (session-level GUCs persist on a pooled connection), `pg_sleep` (burns the full 10 s per call), `nextval` (a real state change if grants are the only guard), `pg_notify`, `pg_advisory_lock`, `lo_import`/`lo_export`, `dblink`/FDW (network egress from the replica), `pg_read_file` (if the role inherited `pg_read_server_files`).

**Triggers.**
- Two conversations share the role. Agent A runs `SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = current_user` and kills agent B's in-flight query.
- `SELECT set_config('statement_timeout', '0', false)` runs in 1 ms; if the 10 s limit was applied with a session-level `SET`, every subsequent statement on that pooled connection is unlimited. The same trick with `work_mem` is a memory DoS.

**Fix.** Function denylist evaluated on the AST (list above plus `pg_read_file`, `pg_ls_dir`, `pg_stat_file`); apply all GUCs per query with `SET LOCAL` inside an explicit transaction; `DISCARD ALL` or a fresh connection per statement; `ALTER ROLE nl2sql SET default_transaction_read_only = on`.

### P1-3. The read-only guarantee is an "or" (L5)

**What breaks.** The single most important safety property is left to deployment interpretation.

**Why.** "A replica *or* a connection with SELECT-only grants": a replica can be promoted (and dev "replicas" are often the primary); SELECT-only grants still allow every function in P1-2. Neither alone is sufficient.

**Fix.** Require *both*: transaction-level read-only (`ALTER ROLE ... SET default_transaction_read_only = on`) and least-privilege grants; add `statement_timeout`, `idle_in_transaction_session_timeout`, and `transaction_timeout` (PG17) via `ALTER ROLE`, not session `SET`; derive the `database` field from `current_database()` / `inet_server_addr()` at connect time, not from config, so a promoted replica is visible.

### P1-4. `db_describe_table` identifier resolution and not-found behaviour are undefined (L35)

**What breaks.** Implementability, repairability, and an injection checklist item.

**Why.** The `table` parameter format is unspecified (`orders` vs `public.orders` vs `"Orders"`); `search_path` decides which `orders` is meant; there is no `table_not_found` or `ambiguous_table` code; and nothing says the catalog lookup must be parameterized. The spec's own example output (`"table": "public.orders"`) implies qualified input while `db_list_tables` returns `schema` and `table` as separate fields, so the composition rule between the two tools is unstated.

**Triggers.**
- `orders` exists in `public` and `sales`. Engineer A resolves via `search_path` and silently describes `sales.orders`; engineer B requires a qualifier and errors. The agent then drafts against the wrong table and gets an unrepairable `parse_error`.
- `table: "x' OR '1'='1"` against a string-built `information_schema.columns` query returns every column in the database, defeating the "exact schema for one table" context contract (security-scan: SQL concatenation without parameterization).

**Fix.** Accept `{ "schema": "...", "table": "..." }` or a strictly validated `schema.table` string (`^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$`, plus an explicit rule for mixed-case identifiers); reject unqualified names when ambiguous with `ambiguous_table` and a `candidates` list; parameterized catalog queries with `quote_ident` for any identifier interpolation; `table_not_found` with did-you-mean.

### P1-5. `sample_values`: source, cost, and privacy unspecified; contradicts L80 (L51, L80)

**What breaks.** Cost, privacy, and the "only `sql_execute` touches data" invariant.

**Why.** "Up to 5 most frequent values for low-cardinality columns" does not say whether the source is `pg_stats` (cheap, sampled, may be empty or invisible to a non-owner role) or a live `GROUP BY` (exact, but a full scan per column). "Low-cardinality" has no threshold; "null for wide ones" uses a different word ("wide") for the same concept.

**Triggers.**
- `db_describe_table` on a 30-column 48M-row table, implemented as live `GROUP BY`: 30 full scans, no timeout, every time the agent introspects.
- A 50-row `users` test table: `email` has cardinality 50, which is "low", so five real email addresses are returned to the model and may be echoed to the user.

**Fix.** Source order: `pg_stats.most_common_vals` first; fallback to a `TABLESAMPLE`-bounded query with its own 2 s timeout; threshold `n_distinct <= 50`; exclusion list by column-name pattern and type; document that this field is data-touching and why it is worth it.

### P1-6. Result value serialization is unspecified (L88-89)

**What breaks.** Near-zero fabrication.

**Why.** `total_cents: 98120034` is a JSON number. Real analytics returns `numeric` sums above 2^53, `double precision` `NaN`/`Infinity` (invalid JSON), `timestamptz`, arrays, `jsonb`, `uuid`, `bytea`, and NULLs. A JavaScript or Python MCP server with default encoders will silently round large integers or crash on NaN.

**Trigger.** `SELECT SUM(total_cents) FROM orders` returns `98120034123456789`. The agent receives `98120034123456780` and states it. The number *does* appear in the returned data, so the "every figure must trace to a row" guardrail passes while the answer is wrong by 9.

**Fix.** Decimal and bigint values as strings; NaN/Infinity as strings; timestamps as ISO 8601 with offset; bytea as `"<N bytes>"`; add `column_types` to the result so the model knows what it is reading.

### P1-7. Row truncation mechanism is undefined (L85, L100)

**What breaks.** Executability (if wrapped) or the MCP server's memory (if not).

**Why.** "Truncates at `max_rows`" can mean (a) wrap the query as `SELECT * FROM (q) t LIMIT n+1`, (b) fetch with a cursor and stop at n+1, or (c) fetch everything and slice.

**Triggers.** (a) with `SELECT ... ORDER BY 1;` -> syntax error from the wrapper; (c) with a 48M-row result -> the MCP server buffers 48M rows before dropping them.

**Fix.** Parse first, strip exactly one trailing `;`, run through a cursor, fetch n+1 rows, stop, and cancel the remainder server-side; return `truncated: true` plus `rows_returned`.

### P1-8. The query budget is optional and unaccounted (L107)

**What breaks.** A runaway repair loop.

**Why.** "Optional hard cap (e.g. 40 statements)" does not say what counts (do `sql_validate` calls count? does `db_describe_table`?), who enforces it (MCP server or database), or what the agent receives when it is exhausted.

**Trigger.** Agent alternates `sql_validate` / `sql_execute` on a query that times out at 10 s; 80 calls later it has burned 13 minutes of replica time and the spec never told it to stop.

**Fix.** Mandatory budget; counts every database round trip across all four tools; `budget_exceeded` code; `remaining_budget` in every response; `SKILL.md`'s "maximum 2 repair attempts" references the same counter.

### P2-1. `db_list_tables` cannot tell the agent it is incomplete (L13-27)

No `total_matches` / `truncated` / pagination; "sorted by relevance" and "largest/most-documented" name two different orderings with no algorithm; "description names" is not a defined match target; `columns` is unbounded for wide tables; system catalogs are not excluded; empty or `%`/`_` keywords are undefined. *Trigger:* keyword `user` in a 400-table warehouse matches 60 tables; 25 are returned with no flag; `dim_customers` is not among them; the agent drafts against `app_users`.

### P2-2. Response envelope is inconsistent across tools (L5, L40, L64, L88)

`database` is on list/describe but not on validate/execute or any error; `dialect` is only on describe; `SKILL.md` L41 tells the agent to check "sql_validate errors" for dialect, which carry no such field.

### P2-3. No error contract at all for `db_list_tables` / `db_describe_table`

Database unreachable, catalog timeout, permission on catalog, and table-not-found all have no shape. These are the first two calls in every conversation.

### P2-4. No timeouts on `sql_validate`, `db_list_tables`, `db_describe_table`

EXPLAIN on a 15-way join can spend seconds planning; with k candidates the harness multiplies that by k per turn.

### P2-5. `db_describe_table` omits what the reranker needs to check joins and literals

Incoming foreign keys, index columns and uniqueness, partition parent/leaf, column defaults, CHECK constraints, and whether a "table" is a view or foreign table are all absent. The L66 warning "add a created_at predicate" cannot be reasoned about by the agent if it does not know `created_at` is indexed.

### P2-6. `hint` and `position` semantics are undefined (L71)

Whether `hint` is always present, how a did-you-mean is produced (Postgres does not supply one for columns), and whether `position` is a byte or character offset into the raw, trimmed, or wrapped text.

### P2-7. The control condition's safety floor is unstated (L109-121)

"No validation, no row caps" on the same replica is acceptable only if connection-level read-only and statement timeout still apply to `run_sql`. The spec should say so explicitly or the comparison experiment itself becomes the incident.

### P2-8. `permission_denied` has no repair policy

It is not repairable; the contract should say "do not retry, report to user" so the loop does not spend its budget on it.

### P3 items

- `max_rows` edges: 0, negative, float, > 5000 (clamp vs `invalid_parameter`).
- `query` edges: empty, whitespace-only, over N KB, containing `$1` parameters (unsupported: say so), comment-only input.
- `row_estimate` source (`reltuples` can be -1 before the first ANALYZE) and staleness.
- `primary_key` null convention and composite-key column order.
- No `query` echo or `statement_id` in validate/execute responses, which makes correlating k parallel validations in the reranker reliant on transport ordering.
- `sample_values`: `null` vs `[]` for high-cardinality columns.
- `dialect` should be in every response or in a single `db_info` field rather than one tool.
- "enforced server-side" (L101) is ambiguous between MCP server and database server.
- Views, materialized views, and foreign tables are not addressed in `db_list_tables`.

---

## 3. Security checklist result (security-scan format)

| Risk type | Location | Harm | Fix |
|-----------|----------|------|-----|
| SQL injection via tool parameter | L35 (`table`), catalog queries | Unbounded column metadata; contract bypass | Parameterized catalog queries; strict identifier regex (P1-4) |
| Privilege escalation via SELECT-reachable functions | L74, L101 | Kill other sessions, disable timeout, memory DoS, sequence state change, egress | AST function denylist; per-query `SET LOCAL`; read-only transactions (P1-2) |
| Insufficient read-only guarantee | L5 | Writes if "replica" is promoted or grants are broader than assumed | Require transaction read-only + grants + role-level GUCs (P1-3) |
| Secret / PII exposure in metadata | L51 | `sample_values` returns real values for low-cardinality PII columns | Source and exclusion policy (P1-5) |
| Resource exhaustion | L99, L107 | Unlimited 10 s statements; unbounded EXPLAIN/describe | Mandatory budget; timeouts on all tools (P1-1, P1-8, P2-4) |
| Hardcoded credentials | L105 | None found: connection string is configuration and never a parameter | Preserve |
| Path traversal / XSS / deserialization | n/a | Not applicable to these contracts | None |

---

## 4. What any redesign MUST preserve (v1 got these right)

1. **Four deterministic tools, judgment in the agent.** Introspection, validation, and execution are mechanical; drafting and interpretation are not. Keep the boundary exactly where L3 draws it.
2. **Per-table description instead of whole-schema dump** (L31, L53). This is the right context-budget primitive for a small model.
3. **`sample_values` as the literal-check defense** (L51). The concept is the cheapest fix for `'active'` vs `'ACTIVE'`; only its source and policy need defining.
4. **The structured error envelope** `{ code, message, hint, position }` and the principle "never a raw driver string" (L75, L94). Keep the shape; widen the enum and add `sqlstate`.
5. **One shared safety guard between validate and execute**, with execute re-checking independently (L101, L106). The principle is correct even though the current claim overshoots.
6. **Connection string as configuration, never a parameter** (L105). Credentials never enter the model's context.
7. **`database` echo on every response** (L5). The multi-database confusion guard is a good idea; apply it everywhere, including errors.
8. **Statement timeout (10 s), `max_rows` default 1000 / max 5000, and the `truncated` flag** (L85, L99-100). Correct defaults for an analytics replica.
9. **`tables_referenced` in validation output** (L65). This lets the reranker detect schema hallucination by diffing against the tables the agent actually described.
10. **`row_estimate` and the advisory cost warning** (L27, L66). Cost reasoning before execution is the right place for it; it just needs a hard backstop in execute.
11. **`dialect` in metadata** (L52). Small, cheap, prevents MySQL/Postgres confusion.
12. **The 25-table cap and keyword-narrowed listing** (L26). Context discipline is right; add a truncation flag.
13. **The `run_sql` control anti-design** (L109-121). Clean experimental hygiene: the comparison isolates the tool design rather than the model.

---

## 5. Verdict

**Needs rework.**

The architecture (four deterministic tools, structured errors, shared guard, config-held credentials, cost advisory) is sound and should be kept. But v1 cannot be handed to two engineers with the expectation of identical behaviour, its error vocabulary cannot support one-shot repair, its validate/execute parity promise is false in a way that directly undermines the 99.5% target, and its read-only story has concrete bypasses. Three P0 and eight P1 defects must be closed before implementation or fine-tuning data is generated against these contracts.

**P0 count: 3.** **P1 count: 8.** **P2 count: 8.** **P3 count: 9.**
