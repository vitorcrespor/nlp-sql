# nl2sql — a read-only tool suite for natural-language data questions

Four MCP-style tools that let an AI agent turn a natural-language data request into
correct SQL and answer from real rows — without guessing the schema, fabricating numbers,
or running unbounded queries:

| Tool | Purpose |
|---|---|
| `db_list_tables` | find candidate tables (keyword search over names, columns, descriptions) |
| `db_describe_table` | exact columns, types, sample values, row estimates |
| `sql_validate` | parse + permission + cost check before running (batch 1–20) |
| `sql_execute` | run read-only, capped rows, paginated, single query budget |

One wire contract, two interchangeable backends, one transport:

- **`tool-lab/test/mock_server.py` + `mock_server_v2.py`** — pure-stdlib in-process mock (v2 contract layer on a small SQL engine: SELECT/JOIN/GROUP BY/HAVING/ORDER BY/LIMIT/OFFSET/CTE/CASE, Postgres-flavoured coercion and error mapping).
- **`tool-lab/test/pg_server.py`** — the same contract backed by real PostgreSQL 16 (embedded via `pgserver`, or any database via `dsn=`): real parsing (`PREPARE`), real ACLs (`EXPLAIN` under a least-privilege role), real planner cost, read-only transaction + statement timeout + `max_rows`-clamped cursor.
- **`tool-lab/test/mcp_server.py`** — zero-dependency stdio JSON-RPC 2.0 MCP server (stdlib only).

Read-only is enforced server-side in layers and is never left to the agent. Every response
uses the same envelope (`database`, `dialect`, `ok`, `error`) where errors carry a stable
`code`, a repair `hint`, a `position`, and structured `detail` — enough for a one-shot repair.

## Quick start

```powershell
cd tool-lab/test
pip install -r requirements.txt      # pg backend only; the mock backend needs nothing

# mock backend — instant
$env:NL2SQL_BACKEND = "mock"; python mcp_server.py

# real PostgreSQL (embedded dev fixture, or set NL2SQL_PG_DSN for an external database)
$env:NL2SQL_BACKEND = "pg";   python mcp_server.py
```

Register `python mcp_server.py` as a stdio command in any MCP host. Configuration is by
environment variable; see [`tool-lab/test/README.md`](tool-lab/test/README.md) for the full
operator guide (env vars, safety model, operational notes).

## Test gate

```powershell
cd tool-lab/test
.\run_tests.ps1        # 225 tests, ~4-5 min, exits non-zero on the first failing suite
```

225 = 154 mock-contract tests (acceptance 40 / e2e 14 / hard cases 41 / red-team 28 /
differential-oracle fuzz 31) + 54 real-PostgreSQL conformance (the same acceptance + e2e
suites against PG) + 6 PG robustness (connection loss, DSN mode) + 11 MCP transport
(real subprocess JSON-RPC). `-Legacy` adds the 75 v1 contract tests (4 documented,
by-design failures against the promoted v2 spec).

## What is in this repository

| Path | What it is |
|---|---|
| [`tool-lab/design/tools-v2.md`](tool-lab/design/tools-v2.md) | The full tool-contract specification (v2, with v2.1 errata) |
| [`tool-lab/test/`](tool-lab/test/) | Both backends, the MCP server, test suites, benchmark/eval harness, operator README, test history (`report.md`) |
| [`tool-lab/redteam-*.md`](tool-lab/) | Three independent red-team audits (fuzzing, SQL semantics, contract drift) and their resolutions |
| [`tool-lab/judge/review.md`](tool-lab/judge/review.md) | Adversarial design review of the v1 contracts |
| [`tool-lab/eval-runs/eval-report.md`](tool-lab/eval-runs/eval-report.md) | Query-writing evaluation (8 strata, gold-checked answers) |
| [`tool-lab/test/performance-report.md`](tool-lab/test/performance-report.md) | Mock-level latency and validation-cost measurements |
| [`comparison.md`](comparison.md) | Study design: skill + tools vs. a bare LLM with a SQL shell |

The agent-side skill that drives the loop lives outside this repository
(`~/.catpaw/skills/nl2sql`); the specification in `tool-lab/design/tools-v2.md` is
self-contained and is all a backend needs.

## Status

- Spec v2.1 (canonical): envelope, error taxonomy, 7 enforcement layers, cost model, 40 normative acceptance tests.
- 225/225 gate green on both backends and over real MCP transport.
- Known, documented residuals (see `tool-lab/test/report.md`): embedded PostgreSQL is dev-grade (use a DSN in production); mock `AVG`/`SUM(bigint)` formatting divergence (`.2f` vs. full-precision decimals); a P1/P2 template-drift backlog from the contract red-team.
