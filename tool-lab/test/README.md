# nl2sql tool suite — operator README

Four MCP-style tools that let an AI agent answer data questions with SQL,
safely: `db_list_tables`, `db_describe_table`, `sql_validate`, `sql_execute`.
One wire contract (spec: `~/.catpaw/skills/nl2sql/references/tools.md`, v2.1),
two interchangeable backends, one transport.

## Files

| File | What it is |
|---|---|
| `mcp_server.py` | **Operation entry point.** stdio JSON-RPC 2.0 MCP server, stdlib-only. |
| `mock_server.py` + `mock_server_v2.py` | Pure-Python mock backend (in-process, stdlib only). |
| `pg_server.py` | Real-PostgreSQL backend (embedded PG 16 via `pgserver`, or an external DSN). |
| `run_tests.ps1` | The single acceptance-gate command. |
| `test_*.py` | Test suites (see gate below). |
| `benchmark.py`, `gold.py`, `gold.json`, `nl2sql_cli.py` | Eval/benchmark harness. |
| `report.md` | Full test + findings history. |

## Run it

```powershell
# mock backend (instant, no dependencies)
$env:NL2SQL_BACKEND = "mock"; python mcp_server.py

# real PostgreSQL, embedded fixture server (~5 s boot, dev-grade)
$env:NL2SQL_BACKEND = "pg"; python mcp_server.py

# production: point at a real database
$env:NL2SQL_BACKEND = "pg"
$env:NL2SQL_PG_DSN  = "host=replica.example.com dbname=analytics user=ro_agent"
python mcp_server.py
```

Register `python mcp_server.py` as a stdio command in any MCP host.
Speak newline-delimited JSON-RPC: `initialize` → `notifications/initialized`
→ `tools/list` → `tools/call`. The tool envelope is returned verbatim as
`content[0].text` JSON with `isError = not ok`; read `error.code`,
`error.hint`, `error.position`, `error.detail` from the envelope — never from
protocol errors.

## Configuration (environment)

| Variable | Default | Meaning |
|---|---|---|
| `NL2SQL_BACKEND` | `mock` | `mock` or `pg` |
| `NL2SQL_DATABASE_ID` | `analytics-replica` | Identifier echoed in every envelope |
| `NL2SQL_PG_DSN` | unset | External PostgreSQL DSN (pg backend) |
| `NL2SQL_STATEMENT_TIMEOUT_MS` | 10000 | Per-statement server-side timeout |
| `NL2SQL_COST_SCAN_ROWS_WARN` | 10000000 | Cost-envelope warn threshold (rows) |
| `NL2SQL_COST_SCAN_ROWS_BLOCK` | unset | Cost-guard hard block threshold (rows) |
| `NL2SQL_QUERY_BUDGET` | unset | Max `sql_execute` statements per instance |
| `NL2SQL_QUERY_MAX_LENGTH` | 20000 | Max query characters |
| `NL2SQL_LOG_LEVEL` | `info` | `info` or `debug` |

One JSON log line per tool call goes to **stderr** (stdout is the protocol
channel): tool, backend, ok, error code, duration, row_count, truncated.
Result rows are never logged.

## Safety model

Read-only is enforced server-side, in layers: shared Python gates (statement
kind, data-modifying CTE, SELECT INTO, FOR UPDATE, function deny-list) → real
parser (`PREPARE`) → real ACLs (`EXPLAIN` under a least-privilege SELECT-only
role) → cost guard → `SET TRANSACTION READ ONLY` + `statement_timeout` +
cursor with `max_rows` clamping. On the pg backend every executed statement
runs inside a read-only transaction; a `dsn` pointing at a superuser role
still cannot write through `sql_execute` (though granting a read-only role
is strongly recommended).

## The acceptance gate

```powershell
.\run_tests.ps1          # 225 tests, ~4-5 min
.\run_tests.ps1 -Legacy  # + 75 v1-legacy tests (4 documented failures by design)
```

225 = 154 mock (acceptance 40 / e2e 14 / hard 41 / red-team 28 / harder 31)
+ 54 real-PG conformance + 6 PG robustness + 11 MCP transport. The process
exits non-zero on the first failing suite.

## Operational notes

- **Embedded pgserver is dev-grade.** Each process gets its own data dir
  (`%TEMP%\nl2sql_pgserver_<pid>`), removed at exit; crashed predecessors
  are pruned on the next boot (>1 h old, no live postmaster). For production
  use `NL2SQL_PG_DSN` against a real replica.
- **One process, one backend instance, sequential calls** (an internal lock
  also makes concurrent dispatch safe).
- **Connection drops self-heal**: tools reconnect once and return an
  `unavailable` envelope if the database stays down — the agent is told to
  retry once, never to re-lint a working query.
- Windows 10+, Python 3.12. Dependencies (pg backend only):
  `pip install -r requirements.txt`.
