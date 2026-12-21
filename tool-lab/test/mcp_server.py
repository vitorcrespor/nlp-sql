"""MCP server for the nl2sql four-tool suite (stdio JSON-RPC 2.0).

Dependency-free: stdlib only, so it runs wherever the tool suite runs. One
process, one backend instance, sequential calls (the PG instance guards its
single psycopg2 session with a lock, so concurrent dispatch is also safe).

Wire behaviour:
- Requests/responses are newline-delimited JSON-RPC 2.0 on stdin/stdout.
- Log lines (one JSON object per tool call) go to stderr — stdout belongs to
  the protocol. Result rows are never logged.
- The tool envelope {database, dialect, ok, ...|error} is returned verbatim
  as the MCP content[0].text JSON, with isError = not ok. Agents read
  error.code from the envelope; it is never flattened into protocol errors.
- The backend instance is created lazily on the first tools/call, so
  tools/list answers even if the database is down (the failure then surfaces
  as an `unavailable` envelope).
- EOF on stdin (or SIGINT) shuts the process down cleanly: the PG backend's
  close() drops its throwaway database and role; exit code 0.

Configuration (environment variables):
  NL2SQL_BACKEND            mock | pg                        (default: mock)
  NL2SQL_DATABASE_ID        database identifier echoed in every envelope
  NL2SQL_PG_DSN             external PostgreSQL DSN (pg backend, production;
                            omit to boot the embedded fixture server)
  NL2SQL_STATEMENT_TIMEOUT_MS   per-statement timeout        (default: 10000)
  NL2SQL_COST_SCAN_ROWS_WARN    warn threshold, rows         (default: 10000000)
  NL2SQL_COST_SCAN_ROWS_BLOCK   block threshold, rows        (default: unset)
  NL2SQL_QUERY_BUDGET            max sql_execute statements  (default: unset)
  NL2SQL_QUERY_MAX_LENGTH        max query characters        (default: 20000)
  NL2SQL_LOG_LEVEL           info | debug                    (default: info)

Run: python mcp_server.py   (registered in an MCP host as a stdio command)
"""

from __future__ import annotations

import json
import os
import sys
import time

PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "nl2sql-tools"
SERVER_VERSION = "2.1.0"

_TOOLS = [
    {
        "name": "db_list_tables",
        "description": (
            "List tables visible to this connection. Use a keyword (single- "
            "or multi-word) to match table names, column names, or table "
            "descriptions before drafting SQL."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string",
                            "description": "multi-word; matches table/column/description"},
                "schema": {"type": "string", "description": "restrict to one schema"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 25,
                          "default": 25},
                "offset": {"type": "integer", "minimum": 0, "maximum": 100000,
                           "default": 0},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "db_describe_table",
        "description": (
            "Exact columns (names, types, nullability, samples, PK/FK, "
            "indexes) for one table. Call this before writing SQL; never "
            "guess column names."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "table": {"type": "string",
                          "description": "qualified (schema.table) or unqualified"},
                "include_samples": {"type": "boolean", "default": True},
                "format": {"type": "string", "enum": ["full", "compact"],
                           "default": "full"},
            },
            "required": ["table"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "sql_validate",
        "description": (
            "Validate SELECT statements without executing: parse errors with "
            "positions, unknown table/column candidates, dialect errors with "
            "the postgres_equivalent repair, permissions, and a cost "
            "envelope. Accepts one query or a list of 1-20 (batch)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "queries": {"type": "array", "items": {"type": "string"},
                            "minItems": 1, "maxItems": 20,
                            "description": "batch mode: one result per query"},
            },
            "additionalProperties": False,
            "description": "Provide exactly one of query / queries.",
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "sql_execute",
        "description": (
            "Execute one read-only SELECT and return rows (capped by "
            "max_rows; truncated flag says whether more existed). The "
            "statement_text in the response is exactly what ran."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_rows": {"type": "integer", "minimum": 1, "maximum": 5000,
                             "default": 1000,
                             "description": "over-large values are clamped"},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False},
    },
]
_TOOL_NAMES = {t["name"] for t in _TOOLS}


# ----------------------------------------------------------------- config

def _env_int(name: str, default=None, minimum=None):
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return default
    try:
        n = int(v)
    except ValueError:
        _log(level="warn", event="config", **{name: v,
                                              "error": "not an integer; using default"})
        return default
    if minimum is not None and n < minimum:
        _log(level="warn", event="config", **{name: v, "error": "below minimum; using default"})
        return default
    return n


def load_config() -> dict:
    backend = os.environ.get("NL2SQL_BACKEND", "mock").strip().lower()
    if backend not in ("mock", "pg"):
        _log(level="warn", event="config", backend=backend,
             error="unknown NL2SQL_BACKEND; using mock")
        backend = "mock"
    return {
        "backend": backend,
        "database_id": os.environ.get("NL2SQL_DATABASE_ID") or "analytics-replica",
        "pg_dsn": os.environ.get("NL2SQL_PG_DSN") or None,
        "statement_timeout_ms": _env_int("NL2SQL_STATEMENT_TIMEOUT_MS", 10000, 1),
        "cost_scan_rows_warn": _env_int("NL2SQL_COST_SCAN_ROWS_WARN", 10_000_000, 1),
        "cost_scan_rows_block": _env_int("NL2SQL_COST_SCAN_ROWS_BLOCK", None, 1),
        "query_budget": _env_int("NL2SQL_QUERY_BUDGET", None, 1),
        "query_max_length": _env_int("NL2SQL_QUERY_MAX_LENGTH", 20_000, 1),
        "log_level": os.environ.get("NL2SQL_LOG_LEVEL", "info").strip().lower(),
    }


# ----------------------------------------------------------------- logging

def _log(level="info", **fields):
    if level == "debug" and _CFG.get("log_level") != "debug":
        return
    rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "level": level, **fields}
    try:
        sys.stderr.write(json.dumps(rec, default=str, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


_CFG = load_config()
_SERVER = None        # lazily created backend instance


# ----------------------------------------------------------------- backend

def get_server():
    global _SERVER
    if _SERVER is None:
        t0 = time.perf_counter()
        kw = {
            "database_id": _CFG["database_id"],
            "statement_timeout_ms": _CFG["statement_timeout_ms"],
            "cost_scan_rows_warn": _CFG["cost_scan_rows_warn"],
            "cost_scan_rows_block": _CFG["cost_scan_rows_block"],
            "query_budget": _CFG["query_budget"],
            "query_max_length": _CFG["query_max_length"],
        }
        if _CFG["backend"] == "pg":
            from pg_server import PgNL2SQLServerV2
            if _CFG["pg_dsn"]:
                kw["dsn"] = _CFG["pg_dsn"]
            _SERVER = PgNL2SQLServerV2(**kw)
        else:
            from mock_server_v2 import MockNL2SQLServerV2
            _SERVER = MockNL2SQLServerV2(**kw)
        _log(event="backend_init", backend=_CFG["backend"],
             database=_CFG["database_id"],
             ms=int((time.perf_counter() - t0) * 1000))
    return _SERVER


def _shutdown():
    global _SERVER
    if _SERVER is not None:
        try:
            close = getattr(_SERVER, "close", None)
            if close:
                close()
        except Exception as e:
            _log(level="warn", event="shutdown", error=str(e))
        _SERVER = None


# ----------------------------------------------------------------- dispatch

def _rpc_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _call_tool(name: str, arguments: dict) -> dict:
    if name not in _TOOL_NAMES:
        raise ValueError(f"unknown tool: {name}")
    srv = get_server()
    fn = getattr(srv, name)
    t0 = time.perf_counter()
    try:
        envelope = fn(**arguments)
    except TypeError as e:
        raise ValueError(f"invalid arguments for {name}: {e}")
    ms = int((time.perf_counter() - t0) * 1000)
    _log(event="tool_call", tool=name, backend=_CFG["backend"],
         ok=envelope.get("ok"),
         code=(envelope.get("error") or {}).get("code"),
         database=envelope.get("database"),
         ms=ms,
         query_len=len(arguments.get("query") or "") or
                    sum(len(q or "") for q in (arguments.get("queries") or [])),
         row_count=envelope.get("row_count"),
         truncated=envelope.get("truncated"))
    return envelope


def handle_request(req) -> dict:
    """Handle one JSON-RPC request object; return a response or None."""
    if not isinstance(req, dict):
        return None
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}

    # notifications (no id) never get a response
    if req_id is None:
        return None

    if method == "initialize":
        return _rpc_result(req_id, {
            "protocolVersion": (
                params.get("protocolVersion")
                if isinstance(params.get("protocolVersion"), str)
                else PROTOCOL_VERSION),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method == "ping":
        return _rpc_result(req_id, {})
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": _TOOLS})
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _rpc_error(req_id, -32602, "invalid params for tools/call")
        try:
            envelope = _call_tool(name, arguments)
        except ValueError as e:
            return _rpc_error(req_id, -32602, str(e))
        except Exception as e:           # backend construction failure etc.
            _log(level="error", event="tool_call", tool=name,
                 error=str(e))
            return _rpc_result(req_id, {
                "content": [{"type": "text", "text": json.dumps(
                    {"database": _CFG["database_id"], "dialect": "postgres",
                     "ok": False,
                     "error": {"code": "unavailable",
                               "message": f"backend unavailable: {e}",
                               "hint": "retry once; check NL2SQL_PG_DSN "
                                       "or the database",
                               "position": None, "detail": {}}})}],
                "isError": True,
            })
        return _rpc_result(req_id, {
            "content": [{"type": "text",
                         "text": json.dumps(envelope, default=str,
                                            ensure_ascii=False)}],
            "isError": not envelope.get("ok", False),
        })
    return _rpc_error(req_id, -32601, f"method not found: {method}")


def serve():
    _log(event="start", backend=_CFG["backend"],
         database=_CFG["database_id"], pid=os.getpid())
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            out.write(json.dumps(_rpc_error(None, -32700,
                                            f"parse error: {e}")) + "\n")
            out.flush()
            continue
        _log(level="debug", event="request", method=req.get("method")
             if isinstance(req, dict) else type(req).__name__)
        if isinstance(req, list):        # JSON-RPC batch
            responses = [r for r in (handle_request(item) for item in req)
                         if r is not None]
            if responses:
                out.write(json.dumps(responses, default=str) + "\n")
                out.flush()
            continue
        resp = handle_request(req)
        if resp is not None:
            out.write(json.dumps(resp, default=str, ensure_ascii=False) + "\n")
            out.flush()
    # stdin EOF: clean shutdown
    _shutdown()
    _log(event="stop", backend=_CFG["backend"])
    return 0


if __name__ == "__main__":
    try:
        sys.exit(serve())
    except KeyboardInterrupt:
        _shutdown()
        sys.exit(0)
