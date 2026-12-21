"""v2 mock server for the nl2sql tool contracts.

Spec (canonical v2): ~/.catpaw/skills/nl2sql/references/tools.md

Reuses the v1 engine (parser / evaluator / executor in mock_server.py) and layers
the v2 contract on top: response envelope, structured error objects with
position/detail, layered read-only gates, pagination, batch validation, cost
levels, row clamping and value encoding.

Known mock limitations (not exercised by the 40 acceptance tests):
- WITH RECURSIVE, subqueries and set operations are not parsed by the v1 engine.
- `TABLE t` / `VALUES (1)` leaf forms are rejected (v2 accepts them).
- "catalog_unavailable" / "unavailable" / "result_too_large" have no trigger path.
- All public methods are wrapped: RecursionError -> parse_error envelope, any other
  unexpected exception -> internal_error envelope (2026-12-20 red-team fix).
"""

from __future__ import annotations

import math
import re
import time
from datetime import date, datetime
from typing import Callable, Optional

from mock_server import MockNL2SQLServer, SqlError, INDEX_RANGE_SELECTIVITY

__all__ = ["MockNL2SQLServerV2", "DENY_FUNCS", "shared_gates"]

DEFAULT_DATABASE_ID = "analytics-replica"

# 0.5 layer 6: hard function deny-list (lower-case names)
DENY_FUNCS = {
    "pg_sleep", "pg_terminate_backend", "pg_cancel_backend", "pg_read_file",
    "pg_read_binary_file", "pg_ls_dir", "pg_reload_conf", "pg_advisory_lock",
    "pg_advisory_xact_lock", "pg_export_snapshot", "set_config",
    "current_setting", "dblink", "dblink_exec", "lo_import", "lo_export",
    "pg_stat_file", "pg_start_backup", "pg_stop_backup", "pg_switch_wal",
}

_REJECTING_FIRST_WORDS = {
    "INSERT", "UPDATE", "DELETE", "DO", "CALL", "COPY", "EXPLAIN", "VACUUM",
    "LOCK", "SET", "SHOW", "GRANT", "REVOKE", "CREATE", "ALTER", "DROP",
    "TRUNCATE", "MERGE",
}


def _lev(a: str, b: str) -> int:
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _candidates(name: str, options, qualified=False, limit=3) -> list:
    """0.6 rule: edit-distance <= 2 (on the short name), capped at 3,
    sorted by distance then name."""
    name = name.split(".")[-1].lower()
    scored = []
    for o in options:
        short = o.split(".")[-1]
        d = _lev(name, short.lower())
        if d <= 2:
            scored.append((d, short, o if qualified else short))
    scored.sort(key=lambda x: (x[0], x[1]))
    return [x[2] for x in scored[:limit]]


def _pos(query: str, pos1: Optional[int]) -> Optional[dict]:
    """1-based character position -> {line, column, offset} (offset 0-based)."""
    if pos1 is None:
        return None
    off = max(0, min(pos1 - 1, len(query)))
    line = query.count("\n", 0, off) + 1
    col = off - (query.rfind("\n", 0, off) + 1) + 1
    return {"line": line, "column": col, "offset": off}


def _normalize(query: str) -> str:
    """0.7: strip a single trailing semicolon plus trailing whitespace."""
    q = query.rstrip()
    if q.endswith(";"):
        q = q[:-1].rstrip()
    return q


def _plain_err(code: str, message: str, hint, position=None, detail=None) -> dict:
    """Error-dict shape shared by both backends ({code, message, hint,
    position, detail}); identical to the servers' _err helpers."""
    return {"code": code, "message": message, "hint": hint,
            "position": position, "detail": detail or {}}


def cost_warning_text(largest_table, largest_rows) -> str:
    """Spec section 5 warn-level warning template (byte-pinned by acceptance
    test 19); shared by both backends so the text cannot drift."""
    return (f"full scan on {largest_table} (about {largest_rows} rows) — "
            "add a predicate on an indexed column (e.g. a date range) or aggregate")


def shared_gates(query, query_max_length: int) -> Optional[dict]:
    """Contract layers 2-6 (the read-only security gates) that run before any
    parsing: query type/length, empty statement, statement kind,
    data-modifying CTE, SELECT INTO, FOR UPDATE, function deny-list.

    Shared verbatim by the mock engine and the real-PostgreSQL server so the
    security layer cannot drift between backends. Returns a plain error dict
    (see _plain_err) or None."""
    if not isinstance(query, str):
        return _plain_err("invalid_argument", "argument 'query' must be a string",
                          "pass the SQL text", detail={"argument": "query"})
    if len(query) > query_max_length:
        return _plain_err("query_too_long",
                          f"query exceeds {query_max_length} characters",
                          "shorten the query",
                          detail={"max_length": query_max_length})
    if _normalize(query).strip() == "":
        return _plain_err("empty_statement", "query is empty",
                          "write a SELECT statement")
    # layer 5: statement kind
    m = re.match(r"\s*([A-Za-z_][\w]*)", query)
    if m and m.group(1).upper() in _REJECTING_FIRST_WORDS:
        verb = m.group(1).upper()
        return _plain_err("not_select", "only SELECT statements are allowed",
                          f"remove the {verb} statement; this connection is read-only",
                          position=_pos(query, m.start(1) + 1),
                          detail={"statement_type": verb})
    cte = re.search(r"(?is)\bAS\s*\(\s*(DELETE|INSERT|UPDATE)\b", query)
    if cte:
        verb = cte.group(1).upper()
        return _plain_err("not_select", "only SELECT statements are allowed",
                          f"remove the {verb} statement; this connection is read-only",
                          position=_pos(query, cte.start(1) + 1),
                          detail={"statement_type": verb})
    scrubbed = re.sub(r"'(?:[^']|'')*'", "''", query)
    if re.search(r"(?is)^[\s(]*(?:SELECT|WITH)\b.*\bINTO\b", scrubbed):
        return _plain_err("not_select", "only SELECT statements are allowed",
                          "remove the SELECT INTO statement; this connection is read-only",
                          detail={"statement_type": "SELECT INTO"})
    if re.search(r"(?i)\bFOR\s+(?:UPDATE|SHARE|NO\s+KEY|KEY\s+UPDATE|KEY\s+SHARE)\b", query):
        return _plain_err("not_select", "only SELECT statements are allowed",
                          "remove the FOR UPDATE clause; this connection is read-only",
                          detail={"statement_type": "SELECT FOR UPDATE"})
    # layer 6: function deny-list (quoted function heads included)
    for fm in re.finditer(r"\"?([A-Za-z_][\w]*)\"?\s*\(", query):
        fname = fm.group(1).lower()
        if fname in DENY_FUNCS:
            return _plain_err("function_not_allowed",
                              f"function {fname}() is not allowed",
                              f"remove the call to {fname}",
                              position=_pos(query, fm.start(1) + 1),
                              detail={"function": fname})
    return None


class MockNL2SQLServerV2(MockNL2SQLServer):
    """The four tools, per the v2 contract."""

    def __init__(self, database_id: str = DEFAULT_DATABASE_ID, seed: int = 42,
                 extra_tables: Optional[list] = None,
                 cost_scan_rows_warn: int = 10_000_000,
                 cost_scan_rows_block: Optional[int] = None,
                 query_budget: Optional[int] = None,
                 query_max_length: int = 20_000,
                 statement_timeout_ms: int = 10_000,
                 sequences: Optional[set] = None, **gen_kwargs):
        super().__init__(database_id=database_id, seed=seed,
                         extra_tables=extra_tables, **gen_kwargs)
        self.cost_scan_rows_warn = cost_scan_rows_warn
        self.cost_scan_rows_block = cost_scan_rows_block
        self.query_budget = query_budget
        self.query_max_length = query_max_length
        self.statement_timeout_ms = statement_timeout_ms
        self.timeout_hook: Callable[[str, int], bool] = (lambda q, c: False)
        self._sequences = set(sequences) if sequences else {("public", "orders_seq")}
        # Spec 3/5: scan_rows_estimate is a sum and cost_guard fires only when
        # cost_scan_rows_block is configured -> disable the v1 product-based guard.
        self.COST_GUARD_ROWS = float("inf")

    # ------------------------------------------------------------------ envelope

    def _ok(self, extra: dict) -> dict:
        return {"database": self.database_id, "dialect": self.dialect,
                "ok": True, **extra}

    def _fail(self, err: dict) -> dict:
        return {"database": self.database_id, "dialect": self.dialect,
                "ok": False, "error": err}

    @staticmethod
    def _err(code: str, message: str, hint: str, position=None, detail=None) -> dict:
        return {"code": code, "message": message, "hint": hint,
                "position": position, "detail": detail or {}}

    # ------------------------------------------------------------------ tool 1

    def db_list_tables(self, keyword=None, schema=None, limit=None, offset=None) -> dict:
        # argument validation
        if keyword is not None and not isinstance(keyword, str):
            return self._fail(self._err("invalid_argument", "argument 'keyword' must be a string",
                                        "pass a string keyword or omit it",
                                        detail={"argument": "keyword"}))
        kw = (keyword or "").strip()
        if len(kw) > 100:
            return self._fail(self._err(
                "invalid_argument", "argument 'keyword' must be between 1 and 100 characters",
                "shorten the keyword", detail={"argument": "keyword", "min": 1, "max": 100}))
        if limit is None:
            limit = 25
        if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 25):
            return self._fail(self._err(
                "invalid_argument", "argument 'limit' must be between 1 and 25",
                "set limit to 25 or less", detail={"argument": "limit", "min": 1, "max": 25}))
        if offset is None:
            offset = 0
        if isinstance(offset, bool) or not isinstance(offset, int) or not (0 <= offset <= 100000):
            return self._fail(self._err(
                "invalid_argument", "argument 'offset' must be between 0 and 100000",
                "set offset to 0 or page with next_offset",
                detail={"argument": "offset", "min": 0, "max": 100000}))
        if schema is not None:
            if not isinstance(schema, str) or not any(
                    s == schema for (s, _n) in self._tables):
                return self._fail(self._err(
                    "unknown_schema", f"schema '{schema}' does not exist",
                    "call db_list_tables without schema to list all schemas",
                    detail={"schema": schema, "candidates": []}))

        tables = [t for t in self._tables.values() if not t.restricted]
        if schema is not None:
            tables = [t for t in tables if t.schema == schema]

        tokens = [t.lower() for t in kw.split()] if kw else []
        matched = []
        for t in tables:
            hay = {
                "name": t.name.lower(),
                "cols": [c.lower() for c in t.column_names],
                "desc": t.description.lower(),
            }
            if not tokens:
                matched.append((t, None))
                continue
            # AND across tokens, OR across fields
            if not all(tok in hay["name"] or any(tok in c for c in hay["cols"])
                       or tok in hay["desc"] for tok in tokens):
                continue
            name_hit = len(tokens) == 1 and tokens[0] in hay["name"]
            col_hit = any(tok in c for tok in tokens for c in hay["cols"])
            tier = 0 if name_hit else (1 if col_hit else 2)
            match = "table" if name_hit else ("column" if col_hit else "description")
            matched.append((t, match, tier))

        total = len(matched)
        if tokens and total == 0:
            return self._fail(self._err(
                "no_match", f"no table matches keyword '{kw}'",
                "try a shorter keyword, a single word, or a column name from the "
                "question; or call db_list_tables without keyword to browse",
                detail={"keyword": kw}))

        if tokens:
            matched.sort(key=lambda m: (m[2], len(m[0].column_names),
                                        -m[0].row_estimate, m[0].schema, m[0].name))
        else:
            matched.sort(key=lambda m: (-m[0].row_estimate, m[0].schema, m[0].name))

        page = matched[offset:offset + limit]
        out = []
        for m in page:
            t = m[0]
            out.append({
                "schema": t.schema, "table": t.name,
                "columns": list(t.column_names[:20]),
                "column_count": len(t.column_names),
                "row_estimate": t.row_estimate,
                "description": t.description,
                "match": m[1],
            })
        next_offset = offset + limit if offset + limit < total else None
        return self._ok({"tables": out, "total_matches": total,
                         "offset": offset, "limit": limit, "next_offset": next_offset})

    # ------------------------------------------------------------------ tool 2

    def db_describe_table(self, table: str, include_samples: bool = True,
                          format: str = "full") -> dict:
        if not isinstance(table, str) or not (1 <= len(table.strip()) <= 256):
            return self._fail(self._err(
                "invalid_argument", "argument 'table' is required",
                "pass a table name from db_list_tables",
                detail={"argument": "table"}))
        if format not in ("full", "compact"):
            return self._fail(self._err(
                "invalid_argument", "argument 'format' must be 'full' or 'compact'",
                "use 'full' or 'compact'", detail={"argument": "format"}))

        name = table.strip()
        parts = [p.strip().strip('"') for p in name.split(".")]
        if len(parts) == 2:
            schema, tname = parts
        elif len(parts) == 1:
            schema, tname = None, parts[0]
        else:
            return self._fail(self._err(
                "invalid_argument", "argument 'table' must be 'schema.table' or 'table'",
                "pass a table name from db_list_tables",
                detail={"argument": "table"}))

        if schema is None:
            hits = [(s, n) for (s, n) in self._tables if n == tname]
            if len(hits) > 1:
                cands = sorted(f"{s}.{n}" for s, n in hits)
                return self._fail(self._err(
                    "ambiguous_table", f"'{tname}' matches {cands[0]} and {cands[1]}",
                    "qualify the table as schema.table",
                    detail={"table": tname, "candidates": cands}))
            key = hits[0] if hits else (None, None)
        else:
            key = (schema, tname)

        if key in self._sequences or (schema is None and any(
                n == tname for (s, n) in self._sequences)):
            fq = f"{key[0]}.{key[1]}" if key in self._sequences else next(
                f"{s}.{n}" for (s, n) in self._sequences if n == tname)
            return self._fail(self._err(
                "unsupported_object", f"'{fq}' is a sequence, not a table",
                "describe a table or view instead",
                detail={"object_type": "sequence"}))
        if key not in self._tables:
            opts = sorted(f"{s}.{n}" for (s, n) in self._tables)
            cands = _candidates(tname, opts, qualified=True)
            return self._fail(self._err(
                "unknown_table", f"table '{name}' does not exist",
                "call db_list_tables with a keyword to find the right name",
                detail={"table": name, "candidates": cands}))
        t = self._tables[key]
        if t.restricted:
            return self._fail(self._err(
                "permission_denied", f"no permission to read '{t.qualified}'",
                "do not use this table; find another",
                detail={"relation": t.qualified}))

        counters = self._card[key]
        rows = self._rows[key]
        cols = []
        for c in t.columns:
            cnt = counters[c.name]
            distinct = len(cnt) if rows else 0
            if include_samples and rows and distinct <= 200:
                top = sorted(cnt.items(), key=lambda kv: (-kv[1], str(kv[0])))
                sample = [_ser(v) for v, _ in top[:5]]
            else:
                sample = None
            col = {"name": c.name, "type": c.type, "nullable": c.nullable,
                   "default": None, "description": c.description,
                   "sample_values": sample,
                   "distinct_estimate": distinct if rows else None,
                   "is_enum_like": bool(rows and distinct <= 200)}
            if format == "compact":
                col = {k: col[k] for k in
                       ("name", "type", "nullable", "sample_values",
                        "distinct_estimate", "is_enum_like")}
            cols.append(col)

        fk_out = []
        for fk in t.foreign_keys:
            m = re.match(r"([\w]+)\.([\w]+)\(([\w]+)\)", fk.references)
            if m:
                fk_out.append({"columns": list(fk.columns),
                               "references_schema": m.group(1),
                               "references_table": m.group(2),
                               "references_columns": [m.group(3)]})
        resp = {"table": t.qualified, "schema": t.schema, "table_name": t.name,
                "row_estimate": t.row_estimate, "columns": cols,
                "primary_key": list(t.primary_key)}
        if format == "full":
            resp["description"] = t.description
            resp["foreign_keys"] = fk_out
            resp["indexes"] = [{"name": n, "columns": [col], "unique": False}
                               for col, n in t.indexes.items()]
        return self._ok(resp)

    # ------------------------------------------------------------------ tool 3

    def sql_validate(self, query=None, queries=None) -> dict:
        if (query is None) == (queries is None):
            return self._fail(self._err(
                "invalid_argument", "provide either query or queries (1-20 items)",
                "send one query or a list of up to 20",
                detail={"argument": "query"}))
        if query is not None:
            return self._validate_one(query)
        if not isinstance(queries, list) or not (1 <= len(queries) <= 20):
            return self._fail(self._err(
                "invalid_argument", "queries must be a list of 1 to 20 strings",
                "send one query or a list of up to 20",
                detail={"argument": "queries"}))
        results = [self._validate_item(q) for q in queries]
        return self._ok({"results": results})

    def _validate_one(self, query: str) -> dict:
        item = self._validate_item(query)
        if not item["ok"]:
            return self._fail(item["error"])
        return self._ok({k: v for k, v in item.items() if k != "ok"})

    def _validate_item(self, query) -> dict:
        try:
            return self._validate_item_impl(query)
        except RecursionError:
            return {"ok": False, "error": self._err(
                "parse_error", "statement is too deeply nested",
                "reduce the nesting depth of the statement")}
        except Exception:
            return {"ok": False, "error": self._err(
                "internal_error", "unexpected internal error",
                "simplify the statement and retry")}

    def _validate_item_impl(self, query) -> dict:
        gate = self._gates(query)
        if gate is not None:
            return {"ok": False, "error": gate}
        try:
            plan = self._plan(query)
        except SqlError as e:
            return {"ok": False, "error": self._v2_error(e, query)}
        # static = NULL rule (validate-only, spec section 3)
        m = re.search(r"(?i)(?:=|<>)\s*NULL\b", query)
        if m:
            return {"ok": False, "error": self._err(
                "invalid_literal",
                "comparison with NULL using = always returns no rows",
                "use IS NULL or IS NOT NULL",
                position=_pos(query, m.start() + 1),
                detail={"positions": [m.start()]})}
        try:
            cost = self._v2_cost(plan)
        except SqlError as e:
            return {"ok": False, "error": self._v2_error(e, query)}
        return {"ok": True, "tables_referenced": sorted(set(plan.tables_referenced)),
                "functions_called": self._functions_called(plan),
                "cost": cost}

    # ------------------------------------------------------------------ tool 4

    def sql_execute(self, query, max_rows=None) -> dict:
        try:
            return self._sql_execute_impl(query, max_rows)
        except RecursionError:
            self.executed_statements += 1
            return self._fail(self._err(
                "parse_error", "statement is too deeply nested",
                "reduce the nesting depth of the statement"))
        except Exception:
            self.executed_statements += 1
            return self._fail(self._err(
                "internal_error", "unexpected internal error while executing",
                "simplify the statement and retry"))

    def _sql_execute_impl(self, query, max_rows=None) -> dict:
        if not isinstance(query, str):
            return self._fail(self._err(
                "invalid_argument", "argument 'query' must be a string",
                "pass the SQL text", detail={"argument": "query"}))
        if max_rows is None:
            max_rows = 1000
        elif isinstance(max_rows, bool) or not isinstance(max_rows, int):
            return self._fail(self._err(
                "invalid_argument", "argument 'max_rows' must be an integer >= 1",
                "omit max_rows or pass 1-5000", detail={"argument": "max_rows"}))
        elif max_rows < 1:
            return self._fail(self._err(
                "invalid_argument", "argument 'max_rows' must be an integer >= 1",
                "omit max_rows or pass 1-5000", detail={"argument": "max_rows"}))
        max_rows = min(max_rows, 5000)
        if self.query_budget is not None and self.executed_statements >= self.query_budget:
            return self._fail(self._err(
                "budget_exceeded",
                f"query budget of {self.query_budget} statements reached",
                "stop; show the user the SQL you have",
                detail={"budget": self.query_budget, "used": self.executed_statements}))
        gate = self._gates(query)
        if gate is not None:
            self.executed_statements += 1
            return self._fail(gate)
        try:
            plan = self._plan(query)
        except SqlError as e:
            self.executed_statements += 1
            return self._fail(self._v2_error(e, query))
        try:
            scan = self._v2_cost(plan, raise_block=False).get("scan_rows_estimate", 0)
        except SqlError as e:
            self.executed_statements += 1
            return self._fail(self._v2_error(e, query))
        if self.timeout_hook(query, scan):
            self.executed_statements += 1
            return self._fail(self._err(
                "timeout", f"statement exceeded {self.statement_timeout_ms} ms",
                "narrow the time window, filter on an indexed column, or aggregate; "
                "validation passed but the plan was runtime-heavy",
                detail={"timeout_ms": self.statement_timeout_ms,
                        "tables_referenced": sorted(set(plan.tables_referenced))}))
        t0 = time.perf_counter()
        try:
            columns, rows = self._exec_select(plan.sel, {})
        except SqlError as e:
            self.executed_statements += 1
            return self._fail(self._v2_error(e, query))
        except Exception:
            self.executed_statements += 1
            return self._fail(self._err(
                "internal_error", "unexpected internal error while executing",
                "simplify the statement and retry"))
        duration_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))
        self.executed_statements += 1
        if len(columns) > 200:
            return self._fail(self._err(
                "too_many_columns",
                f"result has {len(columns)} columns; maximum is 200",
                "select fewer columns; avoid SELECT *",
                detail={"column_count": len(columns)}))
        items = self._expand_items(plan.sel["items"], plan.sources)
        types = [self._expr_type(e, plan.sources) for e, _alias in items]
        truncated = len(rows) > max_rows
        out_rows = [[self._encode(v, typ) for v, typ in zip(r, types)]
                    for r in rows[:max_rows]]
        return self._ok({
            "columns": columns, "column_types": types, "rows": out_rows,
            "row_count": len(out_rows), "truncated": truncated,
            "max_rows": max_rows, "duration_ms": duration_ms,
            "statement_text": _normalize(query),
        })

    # ------------------------------------------------------------------ gates

    def _gates(self, query) -> Optional[dict]:
        """Layers 2-6 before the parse; one shared implementation for both
        backends (mock_server_v2.shared_gates) so the security layer cannot
        drift."""
        return shared_gates(query, self.query_max_length)

    # ------------------------------------------------------------------ mapping

    def _v2_error(self, e: SqlError, query: str) -> dict:
        code, msg, hint = e.code, e.message, e.hint
        pos = _pos(query, e.position)
        if code == "not_select":
            st = "SELECT"
            m = re.search(r"got (\w+)", msg)
            if m:
                st = m.group(1).upper()
            elif "INTO" in msg:
                st = "SELECT INTO"
            elif "FOR" in msg:
                st = "SELECT FOR UPDATE"
            return self._err("not_select", "only SELECT statements are allowed",
                             f"remove the {st} statement; this connection is read-only",
                             pos, {"statement_type": st})
        if code == "multiple_statements":
            m = re.search(r"got (\d+)", msg)
            n = int(m.group(1)) if m else 2
            return self._err("multiple_statements", "only one statement is allowed",
                             "send only the SELECT", pos, {"statement_count": n})
        if code == "dialect_error":
            return self._err("dialect_error", msg,
                             hint or "rewrite using PostgreSQL syntax", pos,
                             {"feature": msg, "postgres_equivalent": hint})
        if code == "timeout":
            return self._err("timeout", msg,
                             "narrow the time window, filter on an indexed column, "
                             "or aggregate", pos, {"timeout_ms": self.statement_timeout_ms})
        if code == "permission_denied":
            m2 = re.match(r"permission denied for (?:table|schema) ([\w.]+)", msg)
            rel = m2.group(1) if m2 else msg
            return self._err("permission_denied", f"no permission to read '{rel}'",
                             "do not use this relation", pos, {"relation": rel})
        if code == "parse_error":
            m = re.match(r'relation "?([\w.]+)"? does not exist', msg)
            if m:
                opts = sorted(f"{s}.{n}" for (s, n) in self._tables)
                return self._err("unknown_table", f"table '{m.group(1)}' does not exist",
                                 "call db_describe_table on a candidate or pick another table",
                                 pos, {"table": m.group(1),
                                       "candidates": _candidates(m.group(1), opts, True)})
            m = re.match(r'column "?([\w.]+)"? does not exist', msg)
            if m:
                return self._unknown_column(m.group(1), query, pos)
            m = re.match(r'column reference "(\w+)" is ambiguous', msg)
            if m:
                return self._err("ambiguous_column",
                                 f"column '{m.group(1)}' is ambiguous",
                                 f"qualify it as <relation>.{m.group(1)}", pos,
                                 {"column": m.group(1), "relations": [], "positions": []})
            m = re.match(r"function (\w+)\(\.\.\.\) does not exist", msg)
            if m:
                return self._err("unknown_function",
                                 f"function {m.group(1).lower()}(...) does not exist",
                                 hint or "use a supported function or cast arguments",
                                 pos, {"function": m.group(1).lower(),
                                       "signature": f"{m.group(1).lower()}()",
                                       "candidates": []})
            if "permission denied" in msg:
                m2 = re.match(r"permission denied for (?:table|schema) ([\w.]+)", msg)
                rel = m2.group(1) if m2 else msg
                return self._err("permission_denied", f"no permission to read '{rel}'",
                                 "do not use this relation", pos, {"relation": rel})
            near = ""
            m = re.search(r"at or near '?([^']+)'?", msg)
            if m:
                near = m.group(1)
            return self._err("parse_error", f"syntax error near '{near}'" if near else msg,
                             "fix syntax at the marked position", pos,
                             {"expected_tokens": [], "near_token": near})
        if code == "cost_guard":
            return self._err("cost_guard", msg,
                             "add a predicate on the largest scanned table "
                             "(e.g. a date range) or aggregate", pos,
                             getattr(e, "cost_detail", {}))
        return self._err(code, msg, hint or "fix the statement and retry", pos, {})

    def _unknown_column(self, ref: str, query: str, pos) -> dict:
        col = ref.split(".")[-1]
        tables = []
        for m in re.finditer(r"(?i)\bFROM\s+([A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)?)", query):
            tref = m.group(1)
            if "." in tref:
                s, n = tref.split(".", 1)
                key = (s.lower(), n.lower())
            else:
                hits = [(s, n) for (s, n) in self._tables if n == tref.lower()]
                key = hits[0] if len(hits) == 1 else None
            if key and key in self._tables:
                tables.append(self._tables[key])
        cands, relation = [], None
        for t in tables:
            close = _candidates(col, t.column_names)
            if close:
                cands = close
                relation = t.qualified
                break
        if relation is None and tables:
            relation = tables[0].qualified
        rel_col = f"{relation}.{col}" if relation else col
        return self._err("unknown_column", f"column '{rel_col}' does not exist",
                         f"use one of {cands} or call db_describe_table on '{relation}'"
                         if cands and relation else
                         f"call db_describe_table to find the right column name",
                         pos, {"column": col, "relation": relation, "candidates": cands})

    # ------------------------------------------------------------------ cost

    def _v2_cost(self, plan, raise_block: bool = True) -> dict:
        sources, sel = plan.sources, plan.sel
        preds = []
        cross = any(jt == "cross" for jt, _r, _on in sel["joins"])

        def alias_of(colnode):
            if colnode[1] is not None:
                return colnode[1]
            return sources.resolve(None, colnode[2], colnode[3]).split(".", 1)[0]

        def walk(node):
            if not isinstance(node, tuple):
                return
            if node[0] == "cmp":
                l, r = node[2], node[3]
                if l[0] == "col" and r[0] == "num":
                    preds.append((alias_of(l), l[2]))
                elif r[0] == "col" and l[0] == "num":
                    preds.append((alias_of(r), r[2]))
                elif l[0] == "col" and r[0] == "str":
                    preds.append((alias_of(l), l[2]))
                elif r[0] == "col" and l[0] == "str":
                    preds.append((alias_of(r), r[2]))
            for c in node[1:]:
                if isinstance(c, tuple):
                    walk(c)
                elif isinstance(c, list):
                    for x in c:
                        walk(x)

        if sel["where"] is not None:
            walk(sel["where"])
        for _jt, _r, on in sel["joins"]:
            if on is not None:
                walk(on)

        scans = []
        for a, s in sources.map.items():
            if s.table is None:
                scans.append((a, None, int(s.cost or 0), 0))
                continue
            base = s.table.row_estimate
            best = base
            for pa, col in preds:
                if pa == a and (col in s.table.indexes or col in s.table.primary_key):
                    best = min(best, max(1, int(base * INDEX_RANGE_SELECTIVITY)))
            scans.append((a, s.table, best, base))
        scan_sum = sum(x[2] for x in scans)
        if scans:
            big = max(scans, key=lambda x: x[2])
            largest_rows = big[2]
            largest_table = (big[1].qualified if big[1] else big[0])
            has_seq = any(x[2] >= x[3] and x[3] > 0 for x in scans)
        else:
            largest_rows, largest_table, has_seq = 0, None, False

        level = "ok"
        if (raise_block and self.cost_scan_rows_block is not None
                and scan_sum > self.cost_scan_rows_block):
            e = SqlError(
                "cost_guard",
                f"query would scan about {scan_sum} rows, above the limit of "
                f"{self.cost_scan_rows_block}")
            e.cost_detail = {"scan_rows_estimate": scan_sum,
                             "limit": self.cost_scan_rows_block,
                             "largest_scan_table": largest_table}
            raise e
        if scan_sum > self.cost_scan_rows_warn or cross:
            level = "warn"

        warning = None
        if level == "warn" and largest_table:
            warning = cost_warning_text(largest_table, largest_rows)
        return {"total_cost": round(scan_sum / 100.0, 2),
                "scan_rows_estimate": scan_sum,
                "largest_scan_rows": largest_rows,
                "largest_scan_table": largest_table,
                "has_seq_scan": has_seq, "level": level, "warning": warning}

    def _functions_called(self, plan) -> list:
        acc = set()

        def walk(o):
            if isinstance(o, tuple):
                if o and o[0] == "func" and len(o) > 1 and isinstance(o[1], str):
                    acc.add(o[1].lower())
                for c in o:
                    walk(c)
            elif isinstance(o, list):
                for x in o:
                    walk(x)
            elif isinstance(o, dict):
                for v in o.values():
                    walk(v)

        walk(plan.sel)
        return sorted(acc)

    # ------------------------------------------------------------------ encoding

    def _expr_type(self, e, sources) -> str:
        if e[0] == "col":
            try:
                alias = e[1] or sources.resolve(None, e[2], e[3]).split(".", 1)[0]
                src = sources.map.get(alias)
                if src is not None and src.table is not None:
                    for c in src.table.columns:
                        if c.name == e[2]:
                            return c.type
            except SqlError:
                pass
            return "text"
        if e[0] == "func":
            name = e[1]
            if name == "COUNT":
                return "bigint"
            if name in ("SUM", "AVG", "MIN", "MAX"):
                # PostgreSQL result types (PG16):
                #   SUM:  smallint/integer -> bigint, bigint -> numeric,
                #         real/double precision -> double precision, numeric -> numeric
                #   AVG:  smallint/integer/bigint -> numeric,
                #         real/double precision/numeric -> input type
                #   MIN/MAX: always the input type
                args = e[2] or []
                t = self._expr_type(args[0], sources) if args else "numeric"
                tl = t.lower()
                if name == "MIN" or name == "MAX":
                    return t
                if name == "AVG":
                    if tl in ("smallint", "integer", "bigint"):
                        return "numeric"
                    return t
                # SUM
                if tl in ("smallint", "integer"):
                    return "bigint"
                if tl == "bigint":
                    return "numeric"
                return t
            return "text"
        if e[0] == "bin":
            # PG numeric promotion: any double wins, then real, then numeric,
            # then bigint, then integer.
            a = self._expr_type(e[2], sources)
            b = self._expr_type(e[3], sources)
            if e[1] == "||":
                return "text"
            al, bl = a.lower(), b.lower()
            for pair, r in ((("double precision", "float8"), "double precision"),
                            (("real", "float4", "float"), "real"),
                            (("numeric", "decimal"), "numeric"),
                            (("bigint",), "bigint"),
                            (("integer", "smallint", "int"), "integer")):
                if al in pair or bl in pair:
                    return r
            return "integer"
        if e[0] == "cast":
            return e[2]
        if e[0] == "case":
            # type of the first THEN value (Postgres resolves all branches to a
            # common type; the mock reports the first branch's type)
            if len(e) > 2:
                return self._expr_type(e[2], sources)
            return "text"
        if e[0] == "num":
            return "integer" if isinstance(e[1], int) else "numeric"
        if e[0] == "str":
            return "text"
        if e[0] == "lit":
            return "date" if isinstance(e[1], date) and not isinstance(e[1], datetime) \
                else "timestamp"
        return "text"

    @staticmethod
    def _encode(v, typ: str):
        if v is None:
            return None
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return "NaN" if math.isnan(v) \
                else ("Infinity" if v > 0 else "-Infinity")
        t = (typ or "").lower()
        if t.startswith("numeric") or t.startswith("decimal"):
            if isinstance(v, (int, float)):
                return f"{v:.2f}"
            return str(v)
        if isinstance(v, bool):
            return v
        if isinstance(v, (datetime, date)):
            return v.isoformat()
        if isinstance(v, int) and abs(v) > 2 ** 53:
            return str(v)
        if isinstance(v, str) and len(v) > 2000:
            return v[:2000] + "...[truncated]"
        return v


def _ser(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


if __name__ == "__main__":
    s = MockNL2SQLServerV2()
    print(s.db_list_tables("order"))
    print(s.sql_validate("SELECT count(*) FROM public.orders"))
    print(s.sql_execute("SELECT status, COUNT(*) AS n FROM public.orders "
                        "GROUP BY 1 ORDER BY 2 DESC;", max_rows=3))
    print(s.sql_execute("SELECT usrs.contry FROM public.users usrs"))
