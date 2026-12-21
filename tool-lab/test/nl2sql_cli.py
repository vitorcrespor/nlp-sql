"""CLI wrapper exposing the v2 mock tools to eval agents.

Usage (from this directory):
  python nl2sql_cli.py <run_dir> list-tables [--keyword K] [--schema S] [--limit L] [--offset O]
  python nl2sql_cli.py <run_dir> describe <table> [--samples false] [--format compact]
  python nl2sql_cli.py <run_dir> validate --query "SELECT ..."
  python nl2sql_cli.py <run_dir> validate --queries-file <path.json>
  python nl2sql_cli.py <run_dir> execute --query "SELECT ..." [--max-rows N]

- Prints the tool's JSON response (compact).
- Appends every call to <run_dir>/calls.jsonl for run-log grading.
- execute budget: 40 statements per run (persisted in <run_dir>/state.json).
- Server is rebuilt per call from the fixed seed (deterministic); only the
  executed-statement counter persists.

Quoting: use single quotes for SQL string literals.
"""

import argparse
import json
import os
import sys
import time

from mock_server_v2 import MockNL2SQLServerV2

BUDGET = 40


def load_state(run_dir):
    p = os.path.join(run_dir, "state.json")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    return {"executed": 0}


def save_state(run_dir, state):
    with open(os.path.join(run_dir, "state.json"), "w", encoding="utf-8") as f:
        json.dump(state, f)


def log_call(run_dir, tool, resp, ms, summary):
    rec = {"tool": tool, "ok": bool(resp.get("ok")),
           "error_code": (resp.get("error") or {}).get("code"),
           "ms": round(ms, 2), "summary": summary}
    with open(os.path.join(run_dir, "calls.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    sub = ap.add_subparsers(dest="tool", required=True)

    p_lt = sub.add_parser("list-tables")
    p_lt.add_argument("--keyword")
    p_lt.add_argument("--schema")
    p_lt.add_argument("--limit", type=int)
    p_lt.add_argument("--offset", type=int)

    p_d = sub.add_parser("describe")
    p_d.add_argument("table")
    p_d.add_argument("--samples", default="true")
    p_d.add_argument("--format", default="full", choices=["full", "compact"])

    p_v = sub.add_parser("validate")
    p_v.add_argument("--query")
    p_v.add_argument("--queries-file")

    p_e = sub.add_parser("execute")
    p_e.add_argument("--query", required=True)
    p_e.add_argument("--max-rows", type=int)

    a = ap.parse_args()
    os.makedirs(a.run_dir, exist_ok=True)
    state = load_state(a.run_dir)
    srv = MockNL2SQLServerV2(query_budget=BUDGET)
    srv.executed_statements = state["executed"]

    t0 = time.perf_counter()
    if a.tool == "list-tables":
        kwargs = {}
        if a.keyword is not None:
            kwargs["keyword"] = a.keyword
        if a.schema is not None:
            kwargs["schema"] = a.schema
        if a.limit is not None:
            kwargs["limit"] = a.limit
        if a.offset is not None:
            kwargs["offset"] = a.offset
        resp = srv.db_list_tables(**kwargs)
        summary = f"keyword={a.keyword!r} schema={a.schema!r} limit={a.limit} offset={a.offset}"
    elif a.tool == "describe":
        resp = srv.db_describe_table(
            table=a.table, include_samples=(a.samples.lower() != "false"), format=a.format)
        summary = f"table={a.table!r} format={a.format}"
    elif a.tool == "validate":
        if a.queries_file:
            with open(a.queries_file, encoding="utf-8") as f:
                resp = srv.sql_validate(queries=json.load(f))
            summary = f"batch x{len(json.load(open(a.queries_file, encoding='utf-8')))}"
        elif a.query is not None:
            resp = srv.sql_validate(query=a.query)
            summary = f"query={a.query[:200]!r}"
        else:
            resp = srv.sql_validate()
            summary = "no args"
    else:
        kwargs = {"query": a.query}
        if a.max_rows is not None:
            kwargs["max_rows"] = a.max_rows
        resp = srv.sql_execute(**kwargs)
        summary = f"query={a.query[:200]!r} max_rows={a.max_rows}"
    ms = (time.perf_counter() - t0) * 1000

    state["executed"] = srv.executed_statements
    save_state(a.run_dir, state)
    log_call(a.run_dir, a.tool, resp, ms, summary)
    print(json.dumps(resp, ensure_ascii=False, default=str))


if __name__ == "__main__":
    sys.exit(main())
