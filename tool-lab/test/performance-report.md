# v2 nl2sql tool: performance evaluation (mock level)

Harness: `mock_server_v2.py` (pure Python stdlib), in-memory schema,
3,000 orders / 5,000 events / 500 users. Windows, this machine.

Caveat: absolute numbers are mock/Python baselines for contract-cost
regression tracking — they bound the *tool overhead* an agent pays per
call, not production Postgres latency.


## 1. Per-operation latency

| Operation | p50 | p95 | p99 | max | ops/s |
|---|---|---|---|---|---|
| db_list_tables() no keyword | 0.01 ms | 0.01 ms | 0.01 ms | 0.02 ms | 121951 |
| db_list_tables(keyword='order') | 0.01 ms | 0.01 ms | 0.01 ms | 0.03 ms | 74074 |
| db_list_tables(keyword='order status') | 0.01 ms | 0.02 ms | 0.07 ms | 0.12 ms | 68027 |
| db_describe_table(public.orders) | 0.01 ms | 0.01 ms | 0.02 ms | 0.08 ms | 144928 |
| db_describe_table(compact) | 0.01 ms | 0.01 ms | 0.01 ms | 0.01 ms | 135135 |
| sql_validate trivial | 0.03 ms | 0.04 ms | 0.09 ms | 0.09 ms | 31056 |
| sql_validate filter (indexed) | 0.15 ms | 0.20 ms | 0.30 ms | 0.87 ms | 6515 |
| sql_validate join+aggregate | 0.14 ms | 0.24 ms | 0.54 ms | 0.64 ms | 6906 |
| sql_validate full-scan aggregate | 0.06 ms | 0.15 ms | 0.23 ms | 0.40 ms | 15432 |
| sql_validate batch x10 | 0.98 ms | 1.32 ms | 1.69 ms | 1.96 ms | 1023 |
| sql_execute small result (~6 rows) | 4.01 ms | 5.28 ms | 6.18 ms | 6.18 ms | 248 |
| sql_execute aggregate (6 rows) | 2.94 ms | 4.42 ms | 6.90 ms | 6.90 ms | 340 |
| sql_execute 1000 rows (truncated) | 4.25 ms | 6.22 ms | 7.75 ms | 7.75 ms | 231 |
| sql_execute 5000 rows | 10.06 ms | 12.58 ms | 12.70 ms | 12.70 ms | 98 |
| sql_execute join+aggregate | 7.98 ms | 10.78 ms | 11.04 ms | 11.04 ms | 125 |
| sql_execute error path (unknown col) | 0.13 ms | 0.22 ms | 0.33 ms | 0.51 ms | 7752 |

## 2. Schema-size scaling

| Total tables | list keyword p50 | list no-keyword p50 | describe p50 |
|---|---|---|---|
| 6 | 0.01 ms | 0.01 ms | 0.01 ms |
| 106 | 0.15 ms | 0.06 ms | 0.01 ms |
| 506 | 0.68 ms | 0.23 ms | 0.01 ms |
| 1006 | 1.31 ms | 0.42 ms | 0.01 ms |

## 3. Validate vs execute overhead (same query)

| Query | validate p50 | execute p50 | ratio |
|---|---|---|---|
| filter_indexed | 0.09 ms | 4.17 ms | 44.0x |
| join_aggregate | 0.15 ms | 9.65 ms | 64.1x |
| full_scan_aggregate | 0.07 ms | 3.34 ms | 45.0x |

Batch amortization: 10 candidates in one call = 1.19 ms vs 10 single calls ~ 1.09 ms. At mock level wall time is about equal; the real win is 10 -> 1 round-trips and one tool result in the agent's context instead of ten.

## 4. Cost-model sanity (validate estimates)

| Query | scan_rows_estimate | level |
|---|---|---|
| trivial | 0 | ok |
| filter_indexed | 4,821,000 | ok |
| join_aggregate | 51,310,000 | warn |
| full_scan_aggregate | 48,210,000 | warn |

## 5. One-shot repair support (error payload actionability)

| Error case | code | actionable detail | position |
|---|---|---|---|
| unknown_column | `unknown_column` | yes | 12 |
| unknown_table (validate) | `unknown_table` | yes | 16 |
| unknown_table (describe, no near match) | `unknown_table` | yes | - |
| ambiguous_table | `ambiguous_table` | yes | - |
| dialect_error (backticks) | `dialect_error` | yes | 7 |
| multiple_statements | `multiple_statements` | yes | - |
| not_select (DELETE) | `not_select` | yes | 0 |
| function_not_allowed | `function_not_allowed` | yes | 7 |
| invalid_literal (= NULL) | `invalid_literal` | yes | 17 |
| query_too_long | `query_too_long` | yes | - |
| cost_guard | `cost_guard` | yes | - |

**One-shot repair support rate: 11/11 = 100%** (every error carries code + hint; this counts payload detail a repairer can act on programmatically — per spec 0.6, an empty `candidates` array is itself actionable: it tells the repairer to introspect, not guess).

## 6. Resource guards (behavioral)

Budget=3, 4 sequential calls -> ['ok', 'ok', 'ok', 'budget_exceeded'] (blind retries are counted, not free).
Timeout guard fires deterministically: `timeout` (timeout_ms=100).
