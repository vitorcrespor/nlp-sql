# Red-team fuzz report — `MockNL2SQLServerV2` (tool-lab/test)

> **RESOLUTION 2026-12-20:** all P0 findings fixed and pinned by
> `test/test_redteam_regressions.py` (28/28). P0-1 (type_name loop), P0-2 (LIKE
> backtracking), P0-3 (RecursionError), P0-4/P0-5 (unwrapped exec phase, arity
> guards, join fallback, `% 0`/`-text` → NULL per the documented divergence) and
> P0-6 (quoted function heads) no longer escape or hang. P2-1 is partially
> improved (statically decidable failures — GROUP BY validity, LIMIT literal
> type — now fail validation; runtime-only ones still diverge). P2-2/3/4 remain
> open (typed by the MCP layer in production). Full stack after fixes:
> 40/40 + 14/14 + 41/41 + 28/28 + 71/75 legacy.


Target: `mock_server_v2.py` (+ v1 engine `mock_server.py`). Default ctor unless noted.
Every in-process call was wrapped in `try/except Exception` and envelope-checked;
hang suspects ran in isolated subprocesses with timeouts. 1314 in-process calls +
16 subprocess probes. **62 uncaught exceptions escaped public methods (6 root causes),
3 infinite/expponential hangs, 0 envelope violations, 4 P2s.**

## P0 findings

### P0-1. Infinite loop: unclosed `(` in a type modifier (`_Parser.type_name`, mock_server.py:581-584)
- Repro: `MockNL2SQLServerV2().sql_execute("SELECT CAST(1 AS int(")` — never returns (killed at 6 s).
- Variants (all hang): `SELECT CAST('a' AS varchar(10`, `SELECT CAST(1 AS numeric(10,2`, `SELECT 1::text(`.
- Affects `sql_validate` too (same `_plan` path). Cause: `while not self.accept_op(")"): self.i += 1` —
  `peek()` clamps to the end token, which is never `")"`.
- Fix: raise `SqlError("parse_error", ...)` when the token stream hits `end` inside the loop.

### P0-2. Catastrophic backtracking in `_like` (mock_server.py:800-804)
- Repro: `s.sql_execute("SELECT '" + "a"*40 + "' LIKE '" + "%a"*30 + "%'")` — 17.2 s and doubling ~3x per wildcard.
- Measured curve (pattern `('%a')*N + '%'` vs `'a'*40`): N=20 → 0.017 s, N=25 → 0.50 s, N=30 → 17.2 s; N=35+ = hours.
  The 20 000-char query limit does not help: ~30 wildcards suffice. `SELECT 'a'*100 LIKE '%'*2000+'z'+'%'*2000` also hangs.
- Cause: `.*a.*a...` chain built with backtracking `re.fullmatch`.
- Fix: hand-rolled linear-time LIKE matcher (two-pointer/DP), not regex.

### P0-3. `RecursionError` escapes `sql_validate` and `sql_execute` (no parser depth cap)
- Repros (all within the 20 000-char limit, default ctor):
  - `s.sql_validate("SELECT " + "("*100 + "1" + ")"*100)` — **100 parens already crash** (also 500 / 5000 / 19990 flat).
  - `s.sql_execute("SELECT " + "NOT "*2000 + "1")` (600 survives); `"CASE WHEN 1=1 THEN "*300 ... " END"*300` (50 survives);
    `"SELECT 1" + "::int"*3000` (800 survives — parse is iterative, crash is in `_check_expr`); `"SELECT " + "1+"*3000 + "1"`.
- Cause: recursive-descent parse + recursive `_check_expr`/`_ev` with no depth counter.
- Fix: depth counter in `_Parser` (cap ~200 → `parse_error`) and/or guard `_check_expr` depth.

### P0-4. v2 `sql_execute` has no guard around the execution phase (mock_server_v2.py:410-411)
`SqlError`s raised by `_exec_select` escape as raw Python exceptions (v1 wrapped this call; v2 does not):
- `s.sql_execute("SELECT id, COUNT(*) FROM public.users WHERE FALSE")` → `SqlError: column "id" must appear in the GROUP BY clause...`
- `s.sql_execute("SELECT 1 LIMIT 'a'")` (also `LIMIT 1.5`, `LIMIT -1`, `OFFSET -1`, `OFFSET 'x'`) → `SqlError: LIMIT/OFFSET must be a non-negative integer`
- `s.sql_execute("SELECT 'a'::int")`, `SELECT CAST('12.5' AS int)`, `SELECT CAST('a' AS date)` → `SqlError: invalid input syntax...`
- Fix: wrap the post-plan phase in `try/except SqlError` → `self._fail(self._v2_error(e, query))`.

### P0-5. Non-`SqlError` evaluator exceptions escape `sql_execute` (same missing guard, broader class)
- `s.sql_execute("SELECT 1 % 0")` → `ZeroDivisionError` (only `/` guards `b == 0`).
- `SELECT -'a'`, `SELECT -DATE '2024-01-01'` → `TypeError` (unary minus on non-numeric).
- `SELECT ABS('a')` → `TypeError`; `SELECT ABS()` / `NULLIF()` / `NULLIF(1)` / `LOWER()` → `IndexError` (no arity checks).
- `SELECT ROUND('a')`, `ROUND(1.5,'a')`, `ROUND(2.5,1.5)` → `TypeError`; `SELECT DATE('zzz')`, `DATE(123)` → `ValueError`.
- `SELECT SUM(name) FROM public.users`, `AVG(name)` → `TypeError`.
- Mixed-type sort: `SELECT CASE WHEN id%2=0 THEN 'even' ELSE id END AS v FROM public.users ORDER BY 1` → `TypeError` in `_sort_key`.
- Join ON referencing one relation on both sides: `WITH a AS (SELECT 1 AS id) SELECT COUNT(*) FROM a x JOIN a y ON x.id = x.id`
  → `KeyError: 'x.id'` in `_join` (also `... a x LEFT JOIN a y ON y.id = y.id`, and
  `SELECT COUNT(*) FROM public.users u1 JOIN public.users u2 ON u1.id = u1.id WHERE u1.id=5 AND u2.id=7`).
- Fix: outermost `try/except Exception` → `internal_error` envelope in all four public methods (contract requirement).

### P0-6. `AttributeError` escapes `sql_validate` AND `sql_execute`: quoted function name
- Repro: `s.sql_validate('SELECT "COUNT"(*)')` → `AttributeError: 'NoneType' object has no attribute 'lower'`
  (mock_server.py:1144, `_check_expr` — `primary()` sets function name `None` for qident tokens).
- Fix: reject qident function heads in `primary()` or null-check `node[1]` in `_check_expr`.

## P1 findings
None. All ~500 failing responses had exactly `{database, dialect, ok, error}` with non-empty string
`code`/`message`/`hint` and well-formed `position`/`detail`. Envelope discipline held everywhere it was reached.

## P2 findings
1. **validate/execute divergence**: `sql_validate` returns `ok:true` for 33 queries that crash or fail in
   `sql_execute` (all P0-4/P0-5 repros, e.g. `SELECT 1 % 0`, `SELECT id, COUNT(*) FROM public.users WHERE FALSE`,
   `SELECT 1 LIMIT 'a'`, `SELECT 'a'::int`). Statically decidable ones (GROUP BY validity, LIMIT literal type,
   literal-vs-cast-type) should fail validation; fix alongside P0-4/5.
2. `db_describe_table("users", include_samples="yes")` is accepted (no type check) — spec defines `invalid_argument`.
3. Ctor config misuse: `MockNL2SQLServerV2(query_budget="3")` then `sql_execute("SELECT 1")` →
   `TypeError: '>=' not supported between 'int' and 'str'` (kwargs unvalidated; typed by MCP layer in production).
4. Case-sensitive identifiers: `db_describe_table("PUBLIC.users")` → `unknown_table`,
   `db_list_tables(schema="PUBLIC")` → `unknown_schema`, though SQL identifiers are case-insensitive (v1 lowercased; v2 doesn't).

## Observations (spec-gap notes, not defects)
- Failed statements consume the query budget: `V2(query_budget=1)`; `sql_execute("SELEC bad")` then
  `sql_execute("SELECT 1")` → `budget_exceeded`. Budget semantics otherwise correct (no off-by-one, persists,
  `sql_validate`/`db_list_tables` unaffected, `query_budget=0` blocks everything).
- `SELECT id FROM public.users GROUP BY status` silently returns a first-row value for `id` (real PG errors).
- Pagination terminates (no `next_offset` cycle); 1000 sequential interleaved calls complete in 0.04 s, no leaks.

## Coverage summary
| Category | Inputs | Result |
|---|---|---|
| A. Type fuzzing (4 APIs, wrong types/boundaries) | 83 calls | clean envelopes; P2-2/3/4 only |
| B. Malformed SQL (truncation, unbalanced quotes/parens, NUL/control/emoji, comments, empty, 20K boundary, dialect/deny/CTE) | 86 queries / 116 calls | 1 escape (RecursionError, 19990 parens); rest clean |
| C. Recursion depth (parens/NOT/CASE/`::`/`+` chains) | 13 payloads / 26 calls | 9 crash at high depth (P0-3); shallow depths pass |
| D. Evaluator traps | 37 queries / 109 calls | 36 escapes, 8 exception classes (P0-4/5/6) |
| E. State (budget 0/1/2, interleave, 1000 seq, pagination, batch 20-fail/20-ok/mixed) | ~1017 calls | clean; budget-consumption note |
| F. Config/P2 probes | 6 | P2-2/3/4 |
| Subprocess hang probes (type_name ×4, LIKE ×5, deep parens ×2) | 11 + 5 LIKE sizes | 4 infinite loops, 3 LIKE hangs (quantified), 2 fast RecursionError |

**Survived clean**: all argument type/bound checks on the four APIs (incl. `bool` traps, `NaN`, bytes),
length limits, empty/multiple statements, deny-list, dialect traps, CTE shadowing/self-reference,
pagination, budget persistence, batch envelopes, deterministic data, and every failure envelope that was
actually reached.
