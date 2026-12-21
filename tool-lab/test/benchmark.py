"""Performance evaluation of the v2 nl2sql tool implementation (mock level).

Measures, per tool:
  1. Latency percentiles (p50/p95/p99/max) and throughput for representative
     operations drawn from the 8 eval-prompt strata.
  2. Schema-size scaling: 6 -> 1006 tables (db_list_tables, db_describe_table).
  3. Result-size scaling: ~6 -> 5000 returned rows (sql_execute).
  4. Validate-vs-execute overhead on identical queries; batch amortization.
  5. Error-path latency (validation failing + structured error mapping).
  6. One-shot repair support: fraction of seeded error cases whose payload
     carries actionable detail (candidates / positions / counts / equivalents).

Writes performance-report.md next to this script.

Run: python benchmark.py
"""

import statistics
import time

from mock_server import Table, Column
from mock_server_v2 import MockNL2SQLServerV2

REPS_FAST = 200
REPS_EXEC = 30
WARMUP = 5


def pct(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    k = min(len(sorted_vals) - 1, max(0, round(p / 100 * (len(sorted_vals) - 1))))
    return sorted_vals[k]


def bench(fn, reps, warmup=WARMUP):
    for _ in range(warmup):
        fn()
    times = []
    for _ in range(reps):
        t0 = time.perf_counter()
        fn()
        times.append((time.perf_counter() - t0) * 1000.0)
    times.sort()
    return {
        "p50": pct(times, 50), "p95": pct(times, 95), "p99": pct(times, 99),
        "max": times[-1], "ops_s": 1000.0 / (times[len(times) // 2] or 1e-9),
        "n": len(times),
    }


def extra_tables(n):
    out = []
    for i in range(n):
        out.append(Table(
            "public", f"shard_{i:04d}", f"Shard table {i}.", 1_000 + i,
            [Column("id", "bigint", False, "pk"),
             Column("shard_key", "text", False, "key"),
             Column("note", "text", True, "note")],
            ["id"], [], {"id": f"shard_{i:04d}_idx"}))
    return out


QUERIES = {
    "trivial": "SELECT 1",
    "filter_indexed": "SELECT id, status FROM public.orders WHERE user_id = 42",
    "join_aggregate": ("SELECT u.country, COUNT(*) AS n FROM public.orders o "
                       "JOIN public.users u ON o.user_id = u.id GROUP BY 1"),
    "full_scan_aggregate": "SELECT count(*) FROM public.orders",
}


def main():
    srv = MockNL2SQLServerV2()
    lines = []
    w = lines.append

    w("# v2 nl2sql tool: performance evaluation (mock level)\n")
    w("Harness: `mock_server_v2.py` (pure Python stdlib), in-memory schema,")
    w("3,000 orders / 5,000 events / 500 users. Windows, this machine.\n")
    w("Caveat: absolute numbers are mock/Python baselines for contract-cost")
    w("regression tracking — they bound the *tool overhead* an agent pays per")
    w("call, not production Postgres latency.\n")

    # ------------------------------------------------ 1. per-operation latency
    w("\n## 1. Per-operation latency\n")
    ops = [
        ("db_list_tables() no keyword", lambda: srv.db_list_tables(), REPS_FAST),
        ("db_list_tables(keyword='order')", lambda: srv.db_list_tables(keyword="order"), REPS_FAST),
        ("db_list_tables(keyword='order status')", lambda: srv.db_list_tables(keyword="order status"), REPS_FAST),
        ("db_describe_table(public.orders)", lambda: srv.db_describe_table(table="public.orders"), REPS_FAST),
        ("db_describe_table(compact)", lambda: srv.db_describe_table(table="public.orders", format="compact"), REPS_FAST),
        ("sql_validate trivial", lambda: srv.sql_validate(query=QUERIES["trivial"]), REPS_FAST),
        ("sql_validate filter (indexed)", lambda: srv.sql_validate(query=QUERIES["filter_indexed"]), REPS_FAST),
        ("sql_validate join+aggregate", lambda: srv.sql_validate(query=QUERIES["join_aggregate"]), REPS_FAST),
        ("sql_validate full-scan aggregate", lambda: srv.sql_validate(query=QUERIES["full_scan_aggregate"]), REPS_FAST),
        ("sql_validate batch x10", lambda: srv.sql_validate(queries=[QUERIES["filter_indexed"]] * 10), REPS_FAST // 2),
        ("sql_execute small result (~6 rows)", lambda: srv.sql_execute(query=QUERIES["filter_indexed"]), REPS_EXEC),
        ("sql_execute aggregate (6 rows)", lambda: srv.sql_execute(query=QUERIES["full_scan_aggregate"]), REPS_EXEC),
        ("sql_execute 1000 rows (truncated)", lambda: srv.sql_execute(query="SELECT id FROM public.orders"), REPS_EXEC),
        ("sql_execute 5000 rows", lambda: srv.sql_execute(query="SELECT id FROM public.events", max_rows=5000), REPS_EXEC),
        ("sql_execute join+aggregate", lambda: srv.sql_execute(query=QUERIES["join_aggregate"]), REPS_EXEC),
        ("sql_execute error path (unknown col)", lambda: srv.sql_execute(query="SELECT contry FROM public.users"), REPS_FAST),
    ]
    w("| Operation | p50 | p95 | p99 | max | ops/s |")
    w("|---|---|---|---|---|---|")
    results = {}
    for name, fn, reps in ops:
        r = bench(fn, reps)
        results[name] = r
        w(f"| {name} | {r['p50']:.2f} ms | {r['p95']:.2f} ms | {r['p99']:.2f} ms "
          f"| {r['max']:.2f} ms | {r['ops_s']:.0f} |")

    # ------------------------------------------------ 2. schema scaling
    w("\n## 2. Schema-size scaling\n")
    w("| Total tables | list keyword p50 | list no-keyword p50 | describe p50 |")
    w("|---|---|---|---|")
    for n in (0, 100, 500, 1000):
        s = MockNL2SQLServerV2(extra_tables=[(t, []) for t in extra_tables(n)])
        r_kw = bench(lambda: s.db_list_tables(keyword="shard"), REPS_FAST)
        r_all = bench(lambda: s.db_list_tables(), REPS_FAST)
        r_desc = bench(lambda: s.db_describe_table(table="public.orders"), REPS_FAST)
        w(f"| {len(s._tables)} | {r_kw['p50']:.2f} ms | {r_all['p50']:.2f} ms "
          f"| {r_desc['p50']:.2f} ms |")

    # ------------------------------------------------ 3. validate vs execute
    w("\n## 3. Validate vs execute overhead (same query)\n")
    w("| Query | validate p50 | execute p50 | ratio |")
    w("|---|---|---|---|")
    for label in ("filter_indexed", "join_aggregate", "full_scan_aggregate"):
        rv = bench(lambda q=QUERIES[label]: srv.sql_validate(query=q), REPS_FAST)
        re_ = bench(lambda q=QUERIES[label]: srv.sql_execute(query=q), REPS_EXEC)
        w(f"| {label} | {rv['p50']:.2f} ms | {re_['p50']:.2f} ms "
          f"| {re_['p50'] / max(rv['p50'], 1e-9):.1f}x |")
    r1 = bench(lambda: srv.sql_validate(query=QUERIES["filter_indexed"]), REPS_FAST)
    r10 = bench(lambda: srv.sql_validate(queries=[QUERIES["filter_indexed"]] * 10), REPS_FAST // 2)
    w(f"\nBatch amortization: 10 candidates in one call = {r10['p50']:.2f} ms vs "
      f"10 single calls ~ {r1['p50'] * 10:.2f} ms. At mock level wall time is "
      "about equal; the real win is 10 -> 1 round-trips and one tool result "
      "in the agent's context instead of ten.")

    # ------------------------------------------------ 4. cost-model sanity
    w("\n## 4. Cost-model sanity (validate estimates)\n")
    w("| Query | scan_rows_estimate | level |")
    w("|---|---|---|")
    for label, q in QUERIES.items():
        r = srv.sql_validate(query=q)
        if r["ok"]:
            w(f"| {label} | {r['cost']['scan_rows_estimate']:,} | {r['cost']['level']} |")
        else:
            w(f"| {label} | error: {r['error']['code']} | - |")

    # ------------------------------------------------ 5. repair ergonomics
    w("\n## 5. One-shot repair support (error payload actionability)\n")
    cases = [
        ("unknown_column", lambda: srv.sql_validate(query="SELECT usrs.contry FROM public.users usrs"),
         lambda e: e["detail"].get("candidates")),
        ("unknown_table (validate)", lambda: srv.sql_validate(query="SELECT bad FROM nowhere"),
         lambda e: "candidates" in e["detail"]),
        ("unknown_table (describe, no near match)", lambda: srv.db_describe_table(table="public.zzzz"),
         lambda e: e["detail"].get("candidates") is not None),
        ("ambiguous_table", lambda: srv.db_describe_table(table="orders"),
         lambda e: e["detail"].get("candidates")),
        ("dialect_error (backticks)", lambda: srv.sql_validate(query="SELECT `id` FROM public.orders"),
         lambda e: e["detail"].get("postgres_equivalent")),
        ("multiple_statements", lambda: srv.sql_validate(query="SELECT 1; SELECT 2"),
         lambda e: e["detail"].get("statement_count")),
        ("not_select (DELETE)", lambda: srv.sql_validate(query="DELETE FROM public.orders"),
         lambda e: e["detail"].get("statement_type")),
        ("function_not_allowed", lambda: srv.sql_validate(query="SELECT pg_sleep(10)"),
         lambda e: e["detail"].get("function")),
        ("invalid_literal (= NULL)", lambda: srv.sql_validate(query="SELECT 1 WHERE 1 = NULL"),
         lambda e: e["detail"].get("positions") is not None or e["position"]),
        ("query_too_long", lambda: srv.sql_validate(query="SELECT " + "x" * 20001),
         lambda e: e["detail"].get("max_length")),
        ("cost_guard", lambda: MockNL2SQLServerV2(cost_scan_rows_block=50_000_000).sql_validate(
            query=QUERIES["full_scan_aggregate"].replace("orders", "events")),
         lambda e: e["detail"].get("limit") is not None),
    ]
    # ambiguous_table needs a staging fixture
    stag = Table("staging", "orders", "Staging.", 5_000, [Column("id", "bigint", False, "pk")], ["id"], [])
    srv2 = MockNL2SQLServerV2(extra_tables=[(stag, [])])
    cases[3] = ("ambiguous_table", lambda: srv2.db_describe_table(table="orders"),
                lambda e: e["detail"].get("candidates"))

    supported = 0
    w("| Error case | code | actionable detail | position |")
    w("|---|---|---|---|")
    for name, fn, check in cases:
        r = fn()
        e = r["error"]
        ok = bool(check(e))
        supported += ok
        w(f"| {name} | `{e['code']}` | {'yes' if ok else 'NO'} "
          f"| {e['position']['offset'] if e['position'] else '-'} |")
    rate = 100.0 * supported / len(cases)
    w(f"\n**One-shot repair support rate: {supported}/{len(cases)} = {rate:.0f}%** "
      "(every error carries code + hint; this counts payload detail a repairer "
      "can act on programmatically — per spec 0.6, an empty `candidates` array "
      "is itself actionable: it tells the repairer to introspect, not guess).")

    # ------------------------------------------------ 6. budget guard
    w("\n## 6. Resource guards (behavioral)\n")
    b = MockNL2SQLServerV2(query_budget=3)
    guard = []
    for i in range(4):
        r = b.sql_execute(query="SELECT 1")
        guard.append("ok" if r["ok"] else r["error"]["code"])
    w(f"Budget=3, 4 sequential calls -> {guard} (blind retries are counted, not free).")
    t = MockNL2SQLServerV2(statement_timeout_ms=100)
    t.timeout_hook = lambda q, c: True
    r = t.sql_execute(query=QUERIES["full_scan_aggregate"])
    w(f"Timeout guard fires deterministically: `{r['error']['code']}` "
      f"(timeout_ms={r['error']['detail']['timeout_ms']}).")

    report = "\n".join(lines) + "\n"
    with open("performance-report.md", "w", encoding="utf-8") as f:
        f.write(report)
    print(report)


if __name__ == "__main__":
    main()
