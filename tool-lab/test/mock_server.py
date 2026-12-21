"""Mock implementation of the nl2sql tool contracts.

Spec: ~/.catpaw/skills/nl2sql/references/tools.md

Pure Python stdlib. Implements the four tools (db_list_tables, db_describe_table,
sql_validate, sql_execute) against an in-memory synthetic schema:

    public.users, public.orders, public.order_items, public.products, public.events

plus one restricted table (public.admin_audit) that exists in the catalog but has
no SELECT grant, so that `permission_denied` can be triggered.

Every constant that the spec leaves undefined is a module-level constant below and is
listed in report.md ("spec gap -> choice made").

Documented thresholds
---------------------
COST_WARNING_ROWS          1_000_000   rows_scanned_estimate >= this -> cost.warning (advisory)
COST_GUARD_ROWS        1_000_000_000   rows_scanned_estimate >  this -> error cost_guard (hard)
LOW_CARDINALITY_MAX_DISTINCT  20      columns with <= 20 distinct values get sample_values
SAMPLE_VALUES_LIMIT            5     most frequent values returned
STATEMENT_TIMEOUT_S           10     server-side statement timeout (spec)
DEFAULT_MAX_ROWS / MAX_ROWS_CAP  1000 / 5000 (spec); values above the cap are clamped
MAX_TABLES                    25     db_list_tables cap (spec)
"""

from __future__ import annotations

import difflib
import math
import random
import re
import time
from collections import Counter, namedtuple
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Callable, Optional

__all__ = [
    "MockNL2SQLServer", "SqlError", "Table", "Column", "ForeignKey",
    "DATABASE_ID", "DIALECT", "VALIDATE_ERROR_CODES", "EXECUTE_ERROR_CODES",
    "STATEMENT_TIMEOUT_S", "DEFAULT_MAX_ROWS", "MAX_ROWS_CAP", "MAX_TABLES",
    "SAMPLE_VALUES_LIMIT", "LOW_CARDINALITY_MAX_DISTINCT", "COST_WARNING_ROWS",
    "COST_GUARD_ROWS", "TABLE_NOT_FOUND", "BUDGET_EXCEEDED",
]

# --------------------------------------------------------------------------- constants

DATABASE_ID = "analytics-replica"
DIALECT = "postgres"
SEARCH_SCHEMA = "public"

#: The fixed enum from the spec (sql_validate).
VALIDATE_ERROR_CODES = (
    "parse_error", "not_select", "multiple_statements",
    "permission_denied", "dialect_error", "cost_guard",
)
#: sql_execute's example uses code "timeout", which the spec's enum does not list.
EXECUTE_ERROR_CODES = VALIDATE_ERROR_CODES + ("timeout",)

#: Codes the spec gives no name for (spec gaps, see report.md).
TABLE_NOT_FOUND = "table_not_found"
BUDGET_EXCEEDED = "budget_exceeded"

STATEMENT_TIMEOUT_S = 10
DEFAULT_MAX_ROWS = 1000
MAX_ROWS_CAP = 5000
MAX_TABLES = 25
SAMPLE_VALUES_LIMIT = 5
LOW_CARDINALITY_MAX_DISTINCT = 20
COST_WARNING_ROWS = 1_000_000
COST_GUARD_ROWS = 1_000_000_000
INDEX_RANGE_SELECTIVITY = 0.1


# --------------------------------------------------------------------------- errors

class SqlError(Exception):
    """Structured error; `to_dict()` is the wire shape {code, message, hint[, position]}."""

    def __init__(self, code: str, message: str, hint: Optional[str] = None,
                 position: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.position = position

    def to_dict(self) -> dict:
        d = {"code": self.code, "message": self.message, "hint": self.hint}
        if self.position is not None:
            d["position"] = self.position
        return d


# --------------------------------------------------------------------------- schema model

Column = namedtuple("Column", "name type nullable description")
ForeignKey = namedtuple("ForeignKey", "columns references")


class Table:
    def __init__(self, schema: str, name: str, description: str, row_estimate: int,
                 columns: list, primary_key: list, foreign_keys: list,
                 indexes: Optional[dict] = None, restricted: bool = False):
        self.schema = schema
        self.name = name
        self.description = description
        self.row_estimate = int(row_estimate)
        self.columns = list(columns)
        self.primary_key = list(primary_key)
        self.foreign_keys = list(foreign_keys)
        self.indexes = dict(indexes or {})   # column -> index name
        self.restricted = restricted
        self.column_names = [c.name for c in self.columns]

    @property
    def qualified(self) -> str:
        return f"{self.schema}.{self.name}"


def standard_schema() -> list:
    return [
        Table("public", "users", "One row per registered user.", 3_100_000, [
            Column("id", "integer", False, "Surrogate primary key."),
            Column("email", "text", False, "Lower-cased login email, unique."),
            Column("name", "text", True, "Display name."),
            Column("country", "text", True, "ISO-3166 alpha-2 country code, lower-case."),
            Column("status", "text", False, "active|inactive|suspended"),
            Column("created_at", "timestamp", False, "Registration time (UTC)."),
        ], ["id"], [], {"email": "users_email_idx", "status": "users_status_idx"}),
        Table("public", "orders", "One row per order, all statuses.", 48_210_000, [
            Column("id", "bigint", False, "Order identifier."),
            Column("user_id", "integer", False, "Buying user."),
            Column("status", "text", False, "created|paid|shipped|delivered|cancelled|test"),
            Column("total_cents", "integer", False, "Order total in cents."),
            Column("created_at", "timestamp", False, "Order creation time (UTC)."),
        ], ["id"], [ForeignKey(["user_id"], "public.users(id)")],
            {"created_at": "orders_created_at_idx", "user_id": "orders_user_id_idx",
             "status": "orders_status_idx"}),
        Table("public", "order_items", "One line per product in an order.", 121_000_000, [
            Column("id", "bigint", False, "Line identifier."),
            Column("order_id", "bigint", False, "Owning order."),
            Column("product_id", "integer", False, "Product bought."),
            Column("quantity", "integer", False, "Units bought."),
            Column("unit_price_cents", "integer", False, "Unit price at purchase time."),
        ], ["id"], [ForeignKey(["order_id"], "public.orders(id)"),
                    ForeignKey(["product_id"], "public.products(id)")],
            {"order_id": "order_items_order_id_idx", "product_id": "order_items_product_id_idx"}),
        Table("public", "products", "Product catalog, active and inactive.", 84_000, [
            Column("id", "integer", False, "Product identifier."),
            Column("name", "text", False, "Display name."),
            Column("category", "text", False, "electronics|home|sports|books|toys|food"),
            Column("price_cents", "integer", False, "List price in cents."),
            Column("active", "boolean", False, "Whether the product can be bought."),
        ], ["id"], [], {"category": "products_category_idx"}),
        Table("public", "events", "Clickstream events, one row per event.", 250_000_000, [
            Column("id", "bigint", False, "Event identifier."),
            Column("user_id", "integer", True, "Acting user, null for anonymous."),
            Column("event_type", "text", False, "page_view|click|purchase|signup|logout"),
            Column("page", "text", False, "Page path."),
            Column("created_at", "timestamp", False, "Event time (UTC)."),
        ], ["id"], [ForeignKey(["user_id"], "public.users(id)")],
            {"created_at": "events_created_at_idx", "user_id": "events_user_id_idx",
             "event_type": "events_type_idx"}),
        Table("public", "admin_audit", "Internal audit trail.", 1_000, [
            Column("id", "bigint", False, "Row id."),
            Column("payload", "text", False, "Audit payload."),
        ], ["id"], [], {}, restricted=True),
    ]


def generate_rows(seed: int = 42, n_users: int = 500, n_orders: int = 3000,
                  n_products: int = 80, n_events: int = 5000) -> dict:
    """Deterministic synthetic data keyed by (schema, table)."""
    rng = random.Random(seed)
    countries = ["us", "br", "cn", "uk", "de", "fr", "in", "jp", "au", "ca", "mx", "es"]
    first = ["ada", "linus", "grace", "alan", "barbara", "dennis", "margaret", "ken", "radia", "tim"]
    last = ["lovelace", "torvalds", "hopper", "turing", "liskov", "ritchie", "hamilton", "thompson", "perlman", "berners-lee"]
    t0 = datetime(2023, 1, 1)
    users = []
    for i in range(1, n_users + 1):
        users.append({
            "id": i,
            "email": f"user{i:04d}@example.com",
            "name": f"{rng.choice(first)} {rng.choice(last)}",
            "country": rng.choice(countries),
            "status": rng.choices(["active", "inactive", "suspended"], [70, 20, 10])[0],
            "created_at": t0 + timedelta(minutes=rng.randrange(365 * 24 * 60)),
        })
    categories = ["electronics", "home", "sports", "books", "toys", "food"]
    products = []
    for i in range(1, n_products + 1):
        products.append({
            "id": i, "name": f"product {i:03d}", "category": rng.choice(categories),
            "price_cents": rng.randrange(199, 50000),
            "active": rng.random() < 0.85,
        })
    order_status = ["created", "paid", "shipped", "delivered", "cancelled", "test"]
    order_w = [5, 20, 15, 45, 12, 3]
    orders, order_items = [], []
    item_id = 0
    for i in range(1, n_orders + 1):
        orders.append({
            "id": i, "user_id": rng.randrange(1, n_users + 1),
            "status": rng.choices(order_status, order_w)[0],
            "total_cents": rng.randrange(500, 500_000),
            "created_at": t0 + timedelta(minutes=rng.randrange(730 * 24 * 60)),
        })
        for _ in range(rng.randrange(1, 5)):
            item_id += 1
            p = rng.choice(products)
            order_items.append({
                "id": item_id, "order_id": i, "product_id": p["id"],
                "quantity": rng.randrange(1, 4), "unit_price_cents": p["price_cents"],
            })
    event_types = ["page_view", "click", "purchase", "signup", "logout"]
    event_w = [55, 25, 8, 7, 5]
    events = []
    for i in range(1, n_events + 1):
        events.append({
            "id": i, "user_id": None if rng.random() < 0.1 else rng.randrange(1, n_users + 1),
            "event_type": rng.choices(event_types, event_w)[0],
            "page": f"/p/{rng.randrange(1, 50)}",
            "created_at": t0 + timedelta(minutes=rng.randrange(730 * 24 * 60)),
        })
    return {
        ("public", "users"): users, ("public", "orders"): orders,
        ("public", "order_items"): order_items, ("public", "products"): products,
        ("public", "events"): events, ("public", "admin_audit"): [],
    }


# --------------------------------------------------------------------------- SQL engine

Token = namedtuple("Token", "kind text value pos")

_TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<comment>--[^\n]*|/\*(?:[^*]|\*(?!/))*\*/)
  | (?P<num>\d+\.\d+|\.\d+|\d+)
  | (?P<str>'(?:[^']|'')*')
  | (?P<qident>"(?:[^"]|"")*")
  | (?P<ident>[A-Za-z_][A-Za-z_0-9$]*)
  | (?P<op>::|\|\||<>|!=|<=|>=|[=<>+\-*/%(),.;:\[\]`])
""", re.X)

RESERVED = {
    "SELECT", "FROM", "WHERE", "GROUP", "BY", "HAVING", "ORDER", "LIMIT", "OFFSET",
    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "OUTER", "ON", "USING", "NATURAL",
    "AND", "OR", "NOT", "AS", "UNION", "EXCEPT", "INTERSECT", "ASC", "DESC", "FETCH",
    "NULLS", "FOR", "INTO", "WITH", "DISTINCT", "ALL", "IN", "LIKE", "ILIKE", "BETWEEN",
    "IS", "NULL", "TRUE", "FALSE", "CASE", "WHEN", "THEN", "ELSE", "END", "ROWS", "ROW",
}

SCALAR_FUNCS = {"LOWER", "UPPER", "ABS", "ROUND", "COALESCE", "DATE", "LENGTH",
                "CHAR_LENGTH", "NULLIF", "PG_SLEEP"}
AGG_FUNCS = {"COUNT", "SUM", "AVG", "MIN", "MAX"}

_NON_PG_FUNCS = {"IFNULL", "ISNULL", "LEN", "DATEDIFF", "DATE_FORMAT", "SUBSTR_INDEX",
                 "STR_TO_DATE", "YEAR", "MONTH", "DAY"}


def _tokenize(sql: str) -> list:
    toks, i, n = [], 0, len(sql)
    while i < n:
        m = _TOKEN_RE.match(sql, i)
        if not m:
            raise SqlError("parse_error", f"syntax error at or near {sql[i]!r}", position=i + 1)
        kind, text = m.lastgroup, m.group()
        if kind in ("ws", "comment"):
            i = m.end()
            continue
        if kind == "num":
            val = float(text) if "." in text else int(text)
        elif kind == "str":
            val = text[1:-1].replace("''", "'")
        elif kind in ("qident", "ident"):
            val = text[1:-1].replace('""', '"') if kind == "qident" else text
        else:
            val = text
        toks.append(Token(kind, text, val, i + 1))
        i = m.end()
    toks.append(Token("end", "", None, n + 1))
    return toks


def _split_statements(toks: list) -> list:
    stmts, cur = [], []
    for t in toks:
        if t.kind == "end":
            if cur:
                stmts.append(cur)
        elif t.kind == "op" and t.text == ";":
            if cur:
                stmts.append(cur)
                cur = []
        else:
            cur.append(t)
    return stmts


def _is_kw(t: Token, *words: str) -> bool:
    return t.kind == "ident" and t.text.upper() in words


class _Parser:
    def __init__(self, toks: list):
        self.toks = toks
        self.i = 0

    def peek(self, k: int = 0) -> Token:
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else self.toks[-1]

    def err(self, msg: str, tok: Optional[Token] = None) -> SqlError:
        t = tok or self.peek()
        return SqlError("parse_error", msg, position=t.pos)

    def is_kw(self, *w):
        return _is_kw(self.peek(), *w)

    def accept_kw(self, *w):
        if self.is_kw(*w):
            t = self.toks[self.i]
            self.i += 1
            return t.text.upper()
        return None

    def expect_kw(self, w):
        if not self.accept_kw(w):
            raise self.err(f"syntax error, expected {w}")

    def is_op(self, *o):
        t = self.peek()
        return t.kind == "op" and t.text in o

    def accept_op(self, *o):
        if self.is_op(*o):
            self.i += 1
            return True
        return False

    def expect_op(self, o):
        if not self.accept_op(o):
            raise self.err(f"syntax error, expected {o!r}")

    def ident(self) -> str:
        t = self.peek()
        if t.kind in ("ident", "qident"):
            self.i += 1
            return t.value.lower() if t.kind == "ident" else t.value
        raise self.err(f"syntax error at or near {t.text!r}", t)

    def _bare_ident_follows(self) -> bool:
        t = self.peek()
        return t.kind == "qident" or (t.kind == "ident" and t.text.upper() not in RESERVED)

    # ---- grammar -------------------------------------------------------------
    def statement(self) -> dict:
        ctes = []
        if self.accept_kw("WITH"):
            if self.accept_kw("RECURSIVE"):
                raise self.err("WITH RECURSIVE is not supported by this mock")
            while True:
                name = self.ident()
                self.accept_kw("AS")
                self.expect_op("(")
                sub = self.select()
                self.expect_op(")")
                ctes.append((name, sub))
                if not self.accept_op(","):
                    break
        sel = self.select()
        sel["ctes"] = ctes
        if self.peek().kind != "end":
            raise self.err(f"syntax error at or near {self.peek().text!r}")
        return sel

    def select(self) -> dict:
        self.expect_kw("SELECT")
        distinct = bool(self.accept_kw("DISTINCT"))
        if not distinct:
            self.accept_kw("ALL")
        items = []
        while True:
            if self.is_op("*"):
                t = self.peek()
                self.i += 1
                items.append((("star", None, t.pos), None))
            elif (self.peek().kind in ("ident", "qident") and self.peek(1).text == "."
                  and self.peek(2).text == "*"):
                t = self.peek()
                self.i += 3
                alias = t.value.lower() if t.kind == "ident" else t.value
                items.append((("star", alias, t.pos), None))
            else:
                e = self.expr()
                alias = None
                if self.accept_kw("AS"):
                    alias = self.ident()
                elif self._bare_ident_follows():
                    alias = self.ident()
                items.append((e, alias))
            if not self.accept_op(","):
                break
        from_, joins = [], []
        if self.accept_kw("FROM"):
            from_.append(self.table_ref())
            while self.accept_op(","):
                from_.append(self.table_ref())
            while True:
                if self.accept_kw("CROSS"):
                    self.expect_kw("JOIN")
                    jt = "cross"
                elif self.accept_kw("INNER"):
                    self.expect_kw("JOIN")
                    jt = "inner"
                elif self.accept_kw("LEFT"):
                    self.accept_kw("OUTER")
                    self.expect_kw("JOIN")
                    jt = "left"
                elif self.accept_kw("JOIN"):
                    jt = "inner"
                else:
                    break
                ref = self.table_ref()
                on = None
                if jt != "cross":
                    self.expect_kw("ON")
                    on = self.expr()
                joins.append((jt, ref, on))
        where = self.expr() if self.accept_kw("WHERE") else None
        group = []
        if self.accept_kw("GROUP"):
            self.expect_kw("BY")
            group.append(self.expr())
            while self.accept_op(","):
                group.append(self.expr())
        having = self.expr() if self.accept_kw("HAVING") else None
        order = []
        if self.accept_kw("ORDER"):
            self.expect_kw("BY")
            while True:
                e = self.expr()
                desc = bool(self.accept_kw("DESC"))
                if not desc:
                    self.accept_kw("ASC")
                nulls = None
                if self.accept_kw("NULLS"):
                    if self.accept_kw("FIRST"):
                        nulls = "first"
                    elif self.accept_kw("LAST"):
                        nulls = "last"
                    else:
                        raise self.err("syntax error at or near end", self.peek())
                order.append((e, desc, nulls))
                if not self.accept_op(","):
                    break
        limit = offset = None
        if self.accept_kw("LIMIT"):
            if not self.accept_kw("ALL"):
                limit = self.expr()
        if self.accept_kw("OFFSET"):
            offset = self.expr()
            self.accept_kw("ROWS") or self.accept_kw("ROW")
            if self.accept_kw("LIMIT") and not self.accept_kw("ALL"):
                limit = self.expr()
        return {"distinct": distinct, "items": items, "from": from_, "joins": joins,
                "where": where, "group": group, "having": having, "order": order,
                "limit": limit, "offset": offset, "ctes": []}

    def table_ref(self) -> dict:
        t = self.peek()
        name = self.ident()
        schema = None
        if self.accept_op("."):
            schema, name = name, self.ident()
        alias = None
        if self.accept_kw("AS"):
            alias = self.ident()
        elif self._bare_ident_follows():
            alias = self.ident()
        return {"schema": schema, "name": name, "alias": alias or name, "pos": t.pos}

    # ---- expressions -----------------------------------------------------------
    def expr(self):
        return self.or_expr()

    def or_expr(self):
        e = self.and_expr()
        while self.is_kw("OR"):
            self.i += 1
            e = ("or", e, self.and_expr())
        return e

    def and_expr(self):
        e = self.not_expr()
        while self.is_kw("AND"):
            self.i += 1
            e = ("and", e, self.not_expr())
        return e

    def not_expr(self):
        if self.accept_kw("NOT"):
            return ("not", self.not_expr())
        return self.predicate()

    def predicate(self):
        left = self.concat()
        if self.accept_kw("IS"):
            neg = bool(self.accept_kw("NOT"))
            self.expect_kw("NULL")
            return ("isnull", left, neg)
        neg = False
        if self.is_kw("NOT") and _is_kw(self.peek(1), "IN", "LIKE", "ILIKE", "BETWEEN"):
            self.i += 1
            neg = True
        if self.accept_kw("IN"):
            self.expect_op("(")
            if self.is_kw("SELECT"):
                raise self.err("subqueries are not supported by this mock")
            lst = [self.expr()]
            while self.accept_op(","):
                lst.append(self.expr())
            self.expect_op(")")
            return ("in", left, lst, neg)
        ci = False
        if self.accept_kw("ILIKE"):
            ci = True
        elif self.accept_kw("LIKE"):
            ci = False
        else:
            ci = None
        if ci is not None:
            return ("like", left, self.concat(), neg, ci)
        if self.accept_kw("BETWEEN"):
            lo = self.concat()
            self.expect_kw("AND")
            hi = self.concat()
            return ("between", left, lo, hi, neg)
        if neg:
            raise self.err("syntax error, expected IN, LIKE or BETWEEN after NOT")
        for op in ("=", "<>", "!=", "<=", ">=", "<", ">"):
            if self.accept_op(op):
                return ("cmp", op, left, self.concat())
        return left

    def concat(self):
        e = self.additive()
        while self.is_op("||"):
            self.i += 1
            e = ("bin", "||", e, self.additive())
        return e

    def additive(self):
        e = self.multiplicative()
        while self.is_op("+", "-"):
            op = self.peek().text
            self.i += 1
            e = ("bin", op, e, self.multiplicative())
        return e

    def multiplicative(self):
        e = self.unary()
        while self.is_op("*", "/", "%"):
            op = self.peek().text
            self.i += 1
            e = ("bin", op, e, self.unary())
        return e

    def unary(self):
        if self.is_op("-"):
            self.i += 1
            return ("neg", self.unary())
        if self.is_op("+"):
            self.i += 1
            return self.unary()
        return self.primary()

    def type_name(self) -> str:
        name = self.ident()
        if name == "double":
            self.ident()
            name = "double precision"
        elif name == "character":
            self.accept_kw("varying")
        if self.accept_op("("):
            while not self.accept_op(")"):
                if self.peek().kind == "end":
                    raise self.err("syntax error: unterminated type modifier", self.peek())
                self.i += 1
        return name

    def primary(self):
        t = self.peek()
        if t.kind == "op" and t.text == "(":
            self.i += 1
            if self.is_kw("SELECT") or self.is_kw("WITH"):
                raise self.err("subqueries are not supported by this mock")
            e = self.expr()
            self.expect_op(")")
        elif t.kind == "num":
            self.i += 1
            e = ("num", t.value)
        elif t.kind == "str":
            self.i += 1
            e = ("str", t.value)
        elif t.kind == "ident" and t.text.upper() == "CASE":
            self.i += 1
            parts = []
            while self.accept_kw("WHEN"):
                cond = self.expr()
                self.expect_kw("THEN")
                parts.append(cond)
                parts.append(self.expr())
            if not parts:
                raise self.err("syntax error: CASE requires at least one WHEN branch", t)
            els = self.expr() if self.accept_kw("ELSE") else ("null",)
            self.expect_kw("END")
            e = ("case", *parts, els)
        elif t.kind in ("ident", "qident"):
            u = t.text.upper() if t.kind == "ident" else None
            if u == "NULL":
                self.i += 1
                e = ("null",)
            elif u in ("TRUE", "FALSE"):
                self.i += 1
                e = ("bool", u == "TRUE")
            elif u in ("DATE", "TIMESTAMP") and self.peek(1).kind == "str":
                self.i += 2
                raw = self.toks[self.i - 1].value
                try:
                    v = date.fromisoformat(raw) if u == "DATE" else datetime.fromisoformat(raw)
                except ValueError:
                    raise self.err(f"invalid input syntax for type {u.lower()}: {raw!r}", t)
                e = ("lit", v)
            elif self.peek(1).text == "(":
                # quoted function head: keep the exact quoted spelling
                name = u if t.kind == "ident" else t.value
                self.i += 2
                if name == "CAST":
                    a = self.expr()
                    self.expect_kw("AS")
                    typ = self.type_name()
                    self.expect_op(")")
                    e = ("cast", a, typ)
                else:
                    distinct = bool(self.accept_kw("DISTINCT"))
                    args = []
                    if self.is_op("*"):
                        self.i += 1
                        args.append(("star", None, t.pos))
                    elif not self.is_op(")"):
                        args.append(self.expr())
                        while self.accept_op(","):
                            args.append(self.expr())
                    self.expect_op(")")
                    e = ("func", name, args, distinct, t.pos)
            elif self.peek(1).text == "." and self.peek(2).kind in ("ident", "qident"):
                c = self.toks[self.i + 2]
                self.i += 3
                tbl = t.value.lower() if t.kind == "ident" else t.value
                col = c.value.lower() if c.kind == "ident" else c.value
                e = ("col", tbl, col, c.pos)
            else:
                self.i += 1
                e = ("col", None, t.value.lower() if t.kind == "ident" else t.value, t.pos)
        else:
            raise self.err(f"syntax error at or near {t.text!r}", t)
        while self.is_op("::"):
            self.i += 1
            e = ("cast", e, self.type_name())
        return e


def _has_agg(node) -> bool:
    if not isinstance(node, tuple):
        return False
    if node[0] == "func" and node[1] in AGG_FUNCS:
        return True
    if node[0] in ("col", "num", "str", "bool", "null", "star", "lit"):
        return False
    for c in node[1:]:
        if isinstance(c, tuple) and _has_agg(c):
            return True
        if isinstance(c, list) and any(_has_agg(x) for x in c):
            return True
    return False


def _cols_of(node):
    """All bare column nodes inside an expression tree."""
    out = []
    if not isinstance(node, tuple):
        return out
    if node[0] == "col":
        return [node]
    for c in node[1:]:
        if isinstance(c, tuple):
            out.extend(_cols_of(c))
        elif isinstance(c, list):
            for x in c:
                if isinstance(x, tuple):
                    out.extend(_cols_of(x))
    return out


def _check_grouped(node, sources, allowed):
    """Postgres: in a grouped query every bare column outside an aggregate must
    be one of the grouped columns."""
    if not isinstance(node, tuple):
        return
    if node[0] == "func" and node[1] in AGG_FUNCS:
        return
    if node[0] == "col":
        if sources.resolve(node[1], node[2], node[3]) not in allowed:
            raise SqlError("parse_error",
                           f'column "{node[2]}" must appear in the GROUP BY clause '
                           f"or be used in an aggregate function",
                           position=node[3])
        return
    for c in node[1:]:
        if isinstance(c, tuple):
            _check_grouped(c, sources, allowed)
        elif isinstance(c, list):
            for x in c:
                if isinstance(x, tuple):
                    _check_grouped(x, sources, allowed)


class _Source:
    __slots__ = ("alias", "table", "columns", "rows", "cost", "full_scans")

    def __init__(self, alias, table, columns, rows, cost=0, full_scans=()):
        self.alias = alias
        self.table = table          # None for CTEs
        self.columns = list(columns)
        self.rows = rows            # list[dict], None during bind
        self.cost = cost
        self.full_scans = list(full_scans)


class _Sources:
    """Alias -> source map with column-resolution cache shared by bind and execute."""

    def __init__(self):
        self.map: dict = {}
        self.cache: dict = {}

    def resolve(self, tbl, col, pos) -> str:
        key = (tbl, col)
        if key in self.cache:
            return self.cache[key]
        if tbl is not None:
            src = self.map.get(tbl)
            if src is None:
                raise SqlError("parse_error", f'missing FROM-clause entry for table "{tbl}"',
                               position=pos)
            if col not in src.columns:
                raise self._no_such_column(tbl, col, pos, [f"{tbl}.{c}" for c in src.columns])
            res = f"{tbl}.{col}"
        else:
            cands = [f"{a}.{c}" for a, s in self.map.items() for c in s.columns if c == col]
            if not cands:
                raise self._no_such_column(None, col, pos,
                                           [f"{a}.{c}" for a, s in self.map.items() for c in s.columns])
            if len(cands) > 1:
                raise SqlError("parse_error", f'column reference "{col}" is ambiguous',
                               position=pos)
            res = cands[0]
        self.cache[key] = res
        return res

    @staticmethod
    def _no_such_column(tbl, col, pos, candidates):
        q = f"{tbl}.{col}" if tbl else col
        hint = None
        close = difflib.get_close_matches(col, [c.split(".")[-1] for c in candidates], n=1, cutoff=0.6)
        if close:
            prefix = f"{tbl}." if tbl else ""
            hint = f"did you mean {prefix}{close[0]}"
        return SqlError("parse_error", f"column {q} does not exist", hint=hint, position=pos)


class _Ctx:
    __slots__ = ("sources", "row", "group")

    def __init__(self, sources: _Sources, row, group=None):
        self.sources = sources
        self.row = row
        self.group = group


class Plan:
    __slots__ = ("sel", "tables_referenced", "cost", "warning", "sources", "full_scans")

    def __init__(self, sel, tables_referenced, cost, warning, sources, full_scans):
        self.sel = sel
        self.tables_referenced = tables_referenced
        self.cost = cost
        self.warning = warning
        self.sources = sources
        self.full_scans = full_scans


def _flip(op: str) -> str:
    return {"<": ">", ">": "<", "<=": ">=", ">=": "<="}.get(op, op)


def _truthy(v) -> bool:
    return v is True


def _to_datetime(v):
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime.combine(v, datetime.min.time())
    return None


def _lit_as(lit, other):
    """Coerce an unknown-typed string literal to `other`'s type the way Postgres
    does for `id = '500'` or `created_at >= '2024-06-01'`. Returns None when the
    literal is not valid for that type (the comparison then yields NULL)."""
    try:
        if isinstance(other, bool):
            return None
        if isinstance(other, int):
            try:
                return int(lit)
            except ValueError:
                return float(lit)
        if isinstance(other, float):
            return float(lit)
        if isinstance(other, datetime):
            return datetime.fromisoformat(lit)
        if isinstance(other, date):
            return date.fromisoformat(lit[:10])
    except (ValueError, TypeError):
        return None
    return None


def _cmp(a, b, op):
    if a is None or b is None:
        return None
    # Postgres coerces unknown-typed (string) literals to the other side's type.
    if isinstance(a, str) and not isinstance(b, str):
        a = _lit_as(a, b)
    elif isinstance(b, str) and not isinstance(a, str):
        b = _lit_as(b, a)
    if a is None or b is None:
        return None
    if isinstance(a, bool) or isinstance(b, bool):
        if not (isinstance(a, bool) and isinstance(b, bool)):
            return None
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)):
        pass
    elif isinstance(a, str) and isinstance(b, str):
        pass
    elif isinstance(a, (date, datetime)) and isinstance(b, (date, datetime)):
        a, b = _to_datetime(a), _to_datetime(b)
    else:
        return None
    if op == "=":
        return a == b
    if op in ("<>", "!="):
        return a != b
    if op == "<":
        return a < b
    if op == ">":
        return a > b
    if op == "<=":
        return a <= b
    return a >= b


def _like(v, pat, ci: bool):
    if v is None or pat is None:
        return None
    s, p = str(v), str(pat)
    if ci:
        s, p = s.lower(), p.lower()
    # Linear-time matcher (no regex: immune to catastrophic backtracking).
    # Postgres default escape: a backslash escapes the next pattern character.
    toks = []
    i = 0
    while i < len(p):
        ch = p[i]
        if ch == "\\" and i + 1 < len(p):
            toks.append(("lit", p[i + 1]))
            i += 2
        elif ch == "%":
            toks.append(("any", None))
            i += 1
        elif ch == "_":
            toks.append(("one", None))
            i += 1
        else:
            toks.append(("lit", ch))
            i += 1
    m = len(toks)
    prev = [False] * (m + 1)
    prev[0] = True
    for j in range(1, m + 1):
        prev[j] = prev[j - 1] and toks[j - 1][0] == "any"
    cur = [False] * (m + 1)
    for ch in s:
        cur[0] = False
        for j in range(1, m + 1):
            kind, lit = toks[j - 1]
            if kind == "any":
                cur[j] = cur[j - 1] or prev[j]
            elif kind == "one":
                cur[j] = prev[j - 1]
            else:
                cur[j] = prev[j - 1] and ch == lit
        prev, cur = cur, prev
    return prev[m]


def _fmt_rows(n: int) -> str:
    if n >= 10 ** 9:
        return f"{n / 10 ** 9:.1f}B" if n < 10 ** 10 else f"{n / 10 ** 9:.0f}B"
    if n >= 10 ** 6:
        return f"{n / 10 ** 6:.1f}M" if n < 10 ** 7 else f"{n / 10 ** 6:.0f}M"
    if n >= 10 ** 3:
        return f"{n / 10 ** 3:.0f}K"
    return str(n)


def _ser(v):
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    return v


# --------------------------------------------------------------------------- server

class MockNL2SQLServer:
    """In-memory mock of the four nl2sql tools."""

    def __init__(self, database_id: str = DATABASE_ID, seed: int = 42,
                 extra_tables: Optional[list] = None, **gen_kwargs):
        self.database_id = database_id
        self.dialect = DIALECT
        self.statement_timeout_s = STATEMENT_TIMEOUT_S
        #: optional per-conversation budget (spec: "optional hard cap"); None disables it
        self.query_budget: Optional[int] = None
        self.executed_statements = 0
        #: statement-timeout simulation hook: (query_text, rows_scanned_estimate) -> True means timeout
        self.timeout_hook: Callable[[str, int], bool] = self._default_timeout_hook
        self._tables: dict = {}
        self._rows: dict = {}
        self._card: dict = {}
        for t in standard_schema():
            self._add_table(t, None)
        rows = generate_rows(seed, **gen_kwargs)
        for key, data in rows.items():
            self._rows[key] = data
        for t, data in (extra_tables or []):
            self._add_table(t, data)
        self._recompute_cardinality()

    # -- setup helpers --------------------------------------------------------
    def _add_table(self, table: Table, rows):
        self._tables[(table.schema, table.name)] = table
        self._rows[(table.schema, table.name)] = list(rows or [])

    def _recompute_cardinality(self):
        self._card = {}
        for key, table in self._tables.items():
            counters = {}
            for c in table.column_names:
                counters[c] = Counter(r.get(c) for r in self._rows[key])
            self._card[key] = counters

    # ------------------------------------------------------------------ tool 1
    def db_list_tables(self, keyword: Optional[str] = None) -> dict:
        if keyword is not None and not isinstance(keyword, str):
            raise ValueError("keyword must be a string")
        kw = (keyword or "").strip().lower()      # "" treated as omitted (spec gap)
        scored = []
        for key, t in self._tables.items():
            if t.restricted:
                continue
            if kw:
                score = 0
                if kw in t.name.lower():
                    score += 3
                if any(kw in c.lower() for c in t.column_names):
                    score += 2
                if kw in t.description.lower():
                    score += 1
                if score == 0:
                    continue
            else:
                score = 0
            scored.append((-score, -t.row_estimate, t.name, t))
        scored.sort(key=lambda s: s[:3])
        tables = [{"schema": t.schema, "table": t.name, "columns": list(t.column_names),
                   "row_estimate": t.row_estimate, "description": t.description}
                  for _, _, _, t in scored[:MAX_TABLES]]
        return {"database": self.database_id, "tables": tables}

    # ------------------------------------------------------------------ tool 2
    def db_describe_table(self, table: str) -> dict:
        if not isinstance(table, str):
            raise ValueError("table must be a string")
        name = table.strip()
        schema = None
        if "." in name:
            schema, name = name.split(".", 1)
            schema = schema.strip().lower() or None
        name = name.strip().lower()
        key = (schema or SEARCH_SCHEMA, name)
        if key not in self._tables:
            close = difflib.get_close_matches(name, [k[1] for k in self._tables], n=1, cutoff=0.6)
            hint = f"did you mean {SEARCH_SCHEMA}.{close[0]}" if close else "call db_list_tables to discover tables"
            return {"database": self.database_id,
                    "error": {"code": TABLE_NOT_FOUND,
                              "message": f'relation "{schema + "." if schema else ""}{name}" does not exist',
                              "hint": hint}}
        t = self._tables[key]
        if t.restricted:
            return {"database": self.database_id,
                    "error": {"code": "permission_denied",
                              "message": f'permission denied for table {t.qualified}',
                              "hint": "this table has no SELECT grant on the read-only connection"}}
        counters = self._card[key]
        cols = []
        for c in t.columns:
            cnt = counters[c.name]
            if self._rows[key] and len(cnt) <= LOW_CARDINALITY_MAX_DISTINCT:
                top = sorted(cnt.items(), key=lambda kv: (-kv[1], str(kv[0])))
                sample = [v for v, _ in top[:SAMPLE_VALUES_LIMIT]]
            else:
                sample = None
            cols.append({"name": c.name, "type": c.type, "nullable": c.nullable,
                         "description": c.description, "sample_values": sample})
        return {"database": self.database_id, "table": t.qualified, "dialect": self.dialect,
                "columns": cols, "primary_key": list(t.primary_key),
                "foreign_keys": [{"columns": list(fk.columns), "references": fk.references}
                                 for fk in t.foreign_keys],
                "indexes": list(t.indexes.values())}

    # ------------------------------------------------------------------ tool 3
    def sql_validate(self, query: str) -> dict:
        try:
            plan = self._plan(query)
        except SqlError as e:
            return {"database": self.database_id, "ok": False, "error": e.to_dict()}
        return {"database": self.database_id, "ok": True,
                "tables_referenced": plan.tables_referenced,
                "cost": {"rows_scanned_estimate": plan.cost, "warning": plan.warning}}

    # ------------------------------------------------------------------ tool 4
    def sql_execute(self, query: str, max_rows: Optional[int] = None) -> dict:
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        max_rows = self._normalize_max_rows(max_rows)
        if self.query_budget is not None and self.executed_statements >= self.query_budget:
            return {"database": self.database_id,
                    "error": {"code": BUDGET_EXCEEDED,
                              "message": f"query budget of {self.query_budget} statements is exhausted",
                              "hint": "stop the repair loop and report to the user"}}
        try:
            plan = self._plan(query)           # same guard as sql_validate
            if self.timeout_hook(query, plan.cost):
                raise SqlError("timeout",
                               f"statement exceeded {self.statement_timeout_s}s server-side limit",
                               hint="narrow the time window or aggregate")
            t0 = time.perf_counter()
            columns, rows = self._exec_select(plan.sel, {})
            duration_ms = max(0, int(round((time.perf_counter() - t0) * 1000)))
        except SqlError as e:
            self.executed_statements += 1
            return {"database": self.database_id, "error": e.to_dict()}
        self.executed_statements += 1
        total = len(rows)
        truncated = total > max_rows
        out = [[_ser(v) for v in r] for r in rows[:max_rows]]
        return {"database": self.database_id, "columns": columns, "rows": out,
                "row_count": len(out), "truncated": truncated, "duration_ms": duration_ms}

    @staticmethod
    def _normalize_max_rows(max_rows) -> int:
        if max_rows is None:
            return DEFAULT_MAX_ROWS
        if isinstance(max_rows, bool) or not isinstance(max_rows, int):
            raise ValueError("max_rows must be an integer")
        if max_rows < 1:
            raise ValueError("max_rows must be >= 1")
        return min(max_rows, MAX_ROWS_CAP)

    def _default_timeout_hook(self, query: str, cost: int) -> bool:
        m = re.search(r"pg_sleep\s*\(\s*([0-9.]+)\s*\)", query, re.I)
        return bool(m) and float(m.group(1)) > self.statement_timeout_s

    # ------------------------------------------------------------- shared guard
    ROW_CAP = 20_000_000               # materialised-row safety net for cross joins
    COST_GUARD_ROWS = COST_GUARD_ROWS # v1 product guard; v2 sets inf (spec 3/5)

    def _group_ref(self, e, items, sources):
        """Postgres GROUP BY name resolution: input column first, output alias second."""
        if e[0] == "col" and e[1] is None:
            try:
                sources.resolve(None, e[2], e[3])
                return e
            except SqlError:
                pass
        return self._alias_or_expr(e, items)

    def _plan(self, query: str) -> Plan:
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        toks = _tokenize(query)
        stmts = _split_statements(toks)
        if not stmts:
            raise SqlError("parse_error", "empty statement")
        if len(stmts) > 1:
            raise SqlError("multiple_statements",
                           f"expected exactly one statement, got {len(stmts)}",
                           hint="send one statement per call")
        st = stmts[0] + [Token("end", "", None, len(query) + 1)]
        first = st[0]
        if not _is_kw(first, "SELECT", "WITH"):
            if first.kind == "op" and first.text == "(":
                raise SqlError("parse_error",
                               "subqueries are not supported by this mock",
                               position=first.pos,
                               hint="write a single top-level SELECT")
            word = first.text.upper() if first.kind == "ident" else first.text
            raise SqlError("not_select", f"only SELECT statements are allowed, got {word}",
                           hint="this connection is read-only; use SELECT (or WITH ... SELECT)")
        self._check_read_only(st)
        self._check_dialect(st)
        sel = _Parser(st).statement()
        return self._bind(sel, {})

    @staticmethod
    def _check_read_only(st):
        for i, t in enumerate(st):
            u = t.text.upper() if t.kind == "ident" else None
            if u == "INTO":
                raise SqlError("not_select", "SELECT INTO creates a table and is not allowed",
                               hint="this connection is read-only", position=t.pos)
            if u == "FOR" and _is_kw(st[i + 1], "UPDATE", "SHARE", "NO", "KEY"):
                raise SqlError("not_select", "SELECT FOR UPDATE takes locks and is not allowed",
                               hint="this connection is read-only", position=t.pos)

    @staticmethod
    def _check_dialect(st):
        for i, t in enumerate(st):
            if t.kind == "op" and t.text == "`":
                raise SqlError("dialect_error", "backtick quoting is MySQL syntax",
                               hint='quote identifiers with double quotes ("col")', position=t.pos)
            if t.kind == "op" and t.text == "[":
                raise SqlError("dialect_error", "bracket quoting is SQL Server syntax",
                               hint='quote identifiers with double quotes ("col")', position=t.pos)
            if t.kind != "ident":
                continue
            u = t.text.upper()
            if u == "TOP" and i > 0 and _is_kw(st[i - 1], "SELECT"):
                raise SqlError("dialect_error", "TOP is SQL Server / MS-SQL syntax",
                               hint="use LIMIT n", position=t.pos)
            if u == "LIMIT" and st[i + 1].kind == "num" and st[i + 2].text == ",":
                raise SqlError("dialect_error", "LIMIT offset, count is MySQL syntax",
                               hint="use LIMIT count OFFSET offset", position=t.pos)
            if u in _NON_PG_FUNCS and st[i + 1].text == "(":
                raise SqlError("dialect_error", f"{u}() is not a PostgreSQL function",
                               hint=_DIALECT_HINTS.get(u), position=t.pos)

    # ---------------------------------------------------------------- binding
    def _bind(self, sel: dict, env: dict) -> Plan:
        sources = _Sources()
        tables_referenced, full_scans, cte_cost = [], [], 0
        for name, csel in sel["ctes"]:
            sub = self._bind(csel, dict(env))
            env[name] = _Source(name, None, self._output_columns(csel, sub.sources), None,
                                cost=sub.cost, full_scans=sub.full_scans)
            tables_referenced += sub.tables_referenced
            full_scans += sub.full_scans
            cte_cost += sub.cost
        for ref in sel["from"] + [j[1] for j in sel["joins"]]:
            if ref["alias"] in sources.map:
                raise SqlError("parse_error", f'table name "{ref["alias"]}" specified more than once',
                               position=ref["pos"])
            if ref["schema"] is None and ref["name"] in env:
                sources.map[ref["alias"]] = env[ref["name"]]
                continue
            key = (ref["schema"] or SEARCH_SCHEMA, ref["name"])
            if key not in self._tables:
                if ref["schema"] in ("pg_catalog", "information_schema"):
                    raise SqlError("permission_denied",
                                   f'permission denied for schema {ref["schema"]}', position=ref["pos"],
                                   hint="only the public schema is readable")
                raise SqlError("parse_error", f'relation "{ref["name"]}" does not exist',
                               position=ref["pos"],
                               hint="call db_list_tables to discover tables")
            table = self._tables[key]
            if table.restricted:
                raise SqlError("permission_denied",
                               f"permission denied for table {table.qualified}", position=ref["pos"],
                               hint="this table has no SELECT grant on the read-only connection")
            sources.map[ref["alias"]] = _Source(ref["alias"], table, table.column_names, None)
            if table.qualified not in tables_referenced:
                tables_referenced.append(table.qualified)
        items = self._expand_items(sel["items"], sources)
        aliases = [a for _, a in items if a]
        for e, _ in items:
            self._check_expr(e, sources)
        for _, _, on in sel["joins"]:
            self._check_expr(on, sources)
        for e in [sel["where"], sel["having"]]:
            if e is not None:
                self._check_expr(e, sources)
        group_exprs = []
        for e in sel["group"]:
            ge = self._positional(e, items)
            if ge is None:
                ge = self._group_ref(e, items, sources)
            self._check_expr(ge, sources)
            group_exprs.append(ge)
        grouped = bool(sel["group"]) or _has_agg(sel["having"]) \
            or any(_has_agg(e) for e, _ in items) \
            or any(_has_agg(e) for e, _, _n in sel["order"])
        if grouped:
            # Postgres: bare columns in the select list / HAVING / ORDER BY must
            # be grouped or aggregated.
            allowed = set()
            for ge in group_exprs:
                for c in _cols_of(ge):
                    allowed.add(sources.resolve(c[1], c[2], c[3]))
            check_targets = [x for x, _ in items]
            if sel["having"] is not None:
                check_targets.append(sel["having"])
            for e in check_targets:
                _check_grouped(e, sources, allowed)
        for e, _, _n in sel["order"]:
            oe = self._positional(e, items)
            if oe is None:
                oe = self._alias_or_expr(e, items)
            self._check_expr(oe, sources)
            if grouped:
                _check_grouped(oe, sources, allowed)
        for e in (sel["limit"], sel["offset"]):
            if e is not None:
                self._check_expr(e, _Sources())
        cost, warning, scans = self._estimate(sources, sel)
        full_scans = full_scans + scans
        cost += cte_cost
        if cost > self.COST_GUARD_ROWS:
            raise SqlError("cost_guard",
                           f"estimated {_fmt_rows(cost)} rows scanned exceeds the "
                           f"{_fmt_rows(self.COST_GUARD_ROWS)} cost guard",
                           hint="add equality predicates on indexed columns or narrow the time window")
        if cost >= COST_WARNING_ROWS:
            if full_scans:
                listed = ", ".join(f"{n} ({_fmt_rows(r)} rows)" for n, r in full_scans)
                warning = f"full scan on {listed} — add a created_at predicate or aggregate"
            else:
                warning = (f"estimated {_fmt_rows(cost)} rows scanned across "
                           f"{len(sources.map)} table(s) — add a join predicate or a time filter")
        return Plan(sel, tables_referenced, cost, warning, sources, full_scans)

    @staticmethod
    def _output_columns(sel: dict, sources: _Sources) -> list:
        return [a if a else MockNL2SQLServer._derive_name(e)
                for e, a in MockNL2SQLServer._expand_items(sel["items"], sources)]

    @staticmethod
    def _expand_items(items, sources: _Sources):
        out = []
        for e, alias in items:
            if e[0] == "star":
                aliases = list(sources.map) if e[1] is None else [e[1]]
                for a in aliases:
                    if a not in sources.map:
                        raise SqlError("parse_error", f'missing FROM-clause entry for table "{e[1]}"',
                                       position=e[2])
                    out.extend([(("col", a, c, e[2]), None) for c in sources.map[a].columns])
            else:
                out.append((e, alias))
        return out

    @staticmethod
    def _check_expr(node, sources: _Sources):
        if not isinstance(node, tuple):
            return
        tag = node[0]
        if tag == "col":
            sources.resolve(node[1], node[2], node[3])
            return
        if tag == "func" and node[1] not in AGG_FUNCS | SCALAR_FUNCS:
            raise SqlError("parse_error", f"function {node[1].lower()}(...) does not exist",
                           position=node[4], hint=_FUNC_HINTS.get(node[1]))
        for c in node[1:]:
            if isinstance(c, tuple):
                MockNL2SQLServer._check_expr(c, sources)
            elif isinstance(c, list):
                for x in c:
                    MockNL2SQLServer._check_expr(x, sources)

    @staticmethod
    def _positional(e, items):
        """Resolve a GROUP BY/ORDER BY positional reference (e.g. GROUP BY 1)
        to the corresponding select-list item, per SQL:2003 / Postgres semantics.
        Returns None when e is not a plain integer literal.
        Raises SqlError when the 1-based position is outside the select list."""
        if e[0] == "num" and isinstance(e[1], int) and not isinstance(e[1], bool):
            n = e[1]
            if not 1 <= n <= len(items):
                raise SqlError("parse_error",
                               f"GROUP BY position {n} is not in select list",
                               hint="positional references are 1-based and must match a select-list item")
            return items[n - 1][0]
        return None

    @staticmethod
    def _alias_or_expr(e, items):
        if e[0] == "col" and e[1] is None:
            for ie, alias in items:
                if alias == e[2]:
                    return ie
        return e

    # ---------------------------------------------------------------- cost model
    def _estimate(self, sources: _Sources, sel: dict):
        preds, join_pairs = [], []

        def alias_of(colnode):
            if colnode[1] is not None:
                return colnode[1]
            return sources.resolve(None, colnode[2], colnode[3]).split(".", 1)[0]

        def walk(node):
            if not isinstance(node, tuple):
                return
            if node[0] == "cmp":
                l, r = node[2], node[3]
                if l[0] == "col" and r[0] == "col":
                    join_pairs.append((alias_of(l), alias_of(r)))
                elif l[0] == "col":
                    preds.append((alias_of(l), l[2], node[1], r))
                elif r[0] == "col":
                    preds.append((alias_of(r), r[2], _flip(node[1]), l))
            elif node[0] == "between" and node[1][0] == "col":
                preds.append((alias_of(node[1]), node[1][2], ">=", None))
            elif node[0] == "in" and node[1][0] == "col":
                preds.append((alias_of(node[1]), node[1][2], "in", node[2]))
            for c in node[1:]:
                if isinstance(c, tuple):
                    walk(c)
                elif isinstance(c, list):
                    for x in c:
                        walk(x)

        if sel["where"] is not None:
            walk(sel["where"])
        for _, _, on in sel["joins"]:
            walk(on)
        scans, full = {}, []
        for a, s in sources.map.items():
            if s.table is None:
                scans[a] = s.cost
                continue
            best = s.table.row_estimate
            card = self._card[(s.table.schema, s.table.name)]
            for pa, col, kind, info in preds:
                if pa != a or (col not in s.table.indexes and col not in s.table.primary_key):
                    continue
                distinct = max(1, len(card[col]))
                if kind == "=":
                    cand = s.table.row_estimate / distinct
                elif kind in ("<", "<=", ">", ">="):
                    cand = s.table.row_estimate * INDEX_RANGE_SELECTIVITY
                elif kind == "in":
                    cand = s.table.row_estimate * min(len(info), distinct) / distinct
                else:
                    continue
                best = min(best, cand)
            scans[a] = int(best)
            if best >= s.table.row_estimate and s.table.row_estimate >= COST_WARNING_ROWS:
                full.append((s.table.name, s.table.row_estimate))
        parent = {a: a for a in sources.map}

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for x, y in join_pairs:
            if x in parent and y in parent:
                rx, ry = find(x), find(y)
                if rx != ry:
                    parent[rx] = ry
        comps: dict = {}
        for a in sources.map:
            comps[find(a)] = comps.get(find(a), 0) + scans[a]
        cost = 1
        for v in comps.values():
            cost *= v
        if not comps:
            cost = 0
        return cost, None, full

    # ---------------------------------------------------------------- execution
    def _exec_select(self, sel: dict, outer_env: dict):
        env = dict(outer_env)
        for name, csel in sel["ctes"]:
            cols, rows = self._exec_select(csel, env)
            env[name] = _Source(name, None, cols, [dict(zip(cols, r)) for r in rows])
        sources = _Sources()
        for ref in sel["from"] + [j[1] for j in sel["joins"]]:
            if ref["schema"] is None and ref["name"] in env:
                sources.map[ref["alias"]] = env[ref["name"]]
            else:
                table = self._tables[(ref["schema"] or SEARCH_SCHEMA, ref["name"])]
                sources.map[ref["alias"]] = _Source(ref["alias"], table, table.column_names,
                                                    self._rows[(table.schema, table.name)])
        items = self._expand_items(sel["items"], sources)
        rows = self._join(sources, sel)
        if sel["where"] is not None:
            rows = [r for r in rows if _truthy(self._ev(sel["where"], _Ctx(sources, r)))]
        grouped = bool(sel["group"]) or any(_has_agg(e) for e, _ in items) \
            or _has_agg(sel["having"]) or any(_has_agg(e) for e, _, _n in sel["order"])
        out = []
        if grouped:
            keys: dict = {}
            def _group_expr(g):
                p = self._positional(g, items)
                if p is not None:
                    return p
                if g[0] == "col" and g[1] is None:
                    try:
                        sources.resolve(None, g[2], g[3])
                        return g
                    except SqlError:
                        pass
                return self._alias_or_expr(g, items)
            for r in rows:
                ctx = _Ctx(sources, r)
                k = tuple(_ser(self._ev(_group_expr(g), ctx)) for g in sel["group"])
                keys.setdefault(k, []).append(r)
            groups = list(keys.values())
            if not groups and not sel["group"]:
                groups = [[]]
            for g in groups:
                ctx = _Ctx(sources, g[0] if g else None, g)
                if sel["having"] is not None and not _truthy(self._ev(sel["having"], ctx)):
                    continue
                out.append(([self._ev(e, ctx) for e, _ in items], ctx))
        else:
            for r in rows:
                ctx = _Ctx(sources, r)
                out.append(([self._ev(e, ctx) for e, _ in items], ctx))
        if sel["distinct"]:
            seen, dedup = set(), []
            for vals, ctx in out:
                k = tuple(_ser(v) for v in vals)
                if k not in seen:
                    seen.add(k)
                    dedup.append((vals, ctx))
            out = dedup
        alias_index = {a: i for i, (_, a) in enumerate(items) if a}
        for e, desc, nulls in reversed(sel["order"]):
            ee = self._positional(e, items)
            if ee is None:
                ee = self._alias_or_expr(e, items)
            if ee[0] == "col" and ee[1] is None and ee[2] in alias_index:
                idx = alias_index[ee[2]]
                keyf = lambda ec, idx=idx: ec[0][idx]
            else:
                keyf = lambda ec, ee=ee: self._ev(ee, ec[1])
            nulls_first = desc if nulls is None else (nulls == "first")
            def _sk(ec, keyf=keyf, nulls_first=nulls_first, desc=desc):
                v = keyf(ec)
                if desc:
                    rank = 1 if (v is None) == nulls_first else 0
                else:
                    rank = 0 if (v is None) == nulls_first else 1
                return (rank, _sort_key(v))
            out.sort(key=_sk, reverse=desc)
        limit = offset = None
        base_ctx = _Ctx(sources, rows[0] if rows else None)
        if sel["limit"] is not None:
            limit = self._ev(sel["limit"], base_ctx)
            if not isinstance(limit, int) or limit < 0:
                raise SqlError("parse_error", "LIMIT must be a non-negative integer")
        if sel["offset"] is not None:
            offset = self._ev(sel["offset"], base_ctx)
            if not isinstance(offset, int) or offset < 0:
                raise SqlError("parse_error", "OFFSET must be a non-negative integer")
        if offset:
            out = out[offset:]
        if limit is not None:
            out = out[:limit]
        columns = [a if a else self._derive_name(e) for e, a in items]
        return columns, [vals for vals, _ in out]

    @staticmethod
    def _derive_name(e) -> str:
        if e[0] == "col":
            return e[2]
        if e[0] == "func":
            return e[1].lower()
        if e[0] == "cast":
            return MockNL2SQLServer._derive_name(e[1])
        if e[0] == "case":
            return "case"
        return "?column?"

    def _join(self, sources: _Sources, sel: dict):
        def rows_for(ref):
            src = sources.map[ref["alias"]]
            a = ref["alias"]
            return [{f"{a}.{c}": r.get(c) for c in src.columns} for r in src.rows]

        from_ = sel["from"]
        if not from_:
            return [{}]
        rows = rows_for(from_[0])
        for ref in from_[1:]:
            right = rows_for(ref)
            self._row_cap(len(rows) * len(right))
            rows = [{**l, **r} for l in rows for r in right]
        for jt, ref, on in sel["joins"]:
            right = rows_for(ref)
            a = ref["alias"]
            nulls = {f"{a}.{c}": None for c in sources.map[a].columns}
            new = []
            if (on is not None and on[0] == "cmp" and on[1] == "="
                    and on[2][0] == "col" and on[3][0] == "col"):
                lkey = sources.resolve(on[2][1], on[2][2], on[2][3])
                rkey = sources.resolve(on[3][1], on[3][2], on[3][3])
                if lkey.startswith(a + "."):
                    lkey, rkey = rkey, lkey          # rkey must belong to the right-hand table
                if rkey.startswith(a + ".") and lkey != rkey:
                    index: dict = {}
                    for r in right:
                        index.setdefault(r[rkey], []).append(r)
                    for l in rows:
                        matches = index.get(l[lkey], []) if l[lkey] is not None else []
                        if matches:
                            new.extend({**l, **r} for r in matches)
                        elif jt == "left":
                            new.append({**l, **nulls})
                else:
                    # ON references one relation on both sides (e.g. x.id = x.id):
                    # fall back to the generic nested loop instead of a broken index.
                    for l in rows:
                        matched = False
                        for r in right:
                            m = {**l, **r}
                            if _truthy(self._ev(on, _Ctx(sources, m))):
                                new.append(m)
                                matched = True
                        if jt == "left" and not matched:
                            new.append({**l, **nulls})
            else:
                for l in rows:
                    matched = False
                    for r in right:
                        m = {**l, **r}
                        if on is None or _truthy(self._ev(on, _Ctx(sources, m))):
                            new.append(m)
                            matched = True
                    if jt == "left" and not matched:
                        new.append({**l, **nulls})
            self._row_cap(len(new))
            rows = new
        return rows

    def _row_cap(self, n: int):
        """Safety net: refuse to materialise absurd cross-join products."""
        if n > self.ROW_CAP:
            raise SqlError("cost_guard",
                           f"estimated {_fmt_rows(n)} joined rows exceeds the "
                           f"{_fmt_rows(self.ROW_CAP)} mock row cap",
                           hint="add a join predicate or filter before joining")

    # ---------------------------------------------------------------- evaluator
    def _ev(self, node, ctx: _Ctx):
        tag = node[0]
        if tag in ("num", "str", "bool", "lit"):
            return node[1]
        if tag == "null":
            return None
        if tag == "col":
            if ctx.row is None:
                raise SqlError("parse_error",
                               f'column "{node[2]}" must appear in the GROUP BY clause or be used in an aggregate function',
                               position=node[3])
            return ctx.row[ctx.sources.resolve(node[1], node[2], node[3])]
        if tag == "star":
            return 1
        if tag == "func":
            return self._func(node, ctx)
        if tag == "cmp":
            return _cmp(self._ev(node[2], ctx), self._ev(node[3], ctx), node[1])
        if tag == "bin":
            a = self._ev(node[2], ctx)
            b = self._ev(node[3], ctx)
            op = node[1]
            if a is None or b is None:
                return None
            if op == "||":
                return f"{_ser(a)}{_ser(b)}"
            try:
                _is_date = lambda x: isinstance(x, date) and not isinstance(x, datetime)
                if op == "+":
                    if _is_date(a) and isinstance(b, int) and not isinstance(b, bool):
                        return a + timedelta(days=b)
                    if _is_date(b) and isinstance(a, int) and not isinstance(a, bool):
                        return b + timedelta(days=a)
                    return a + b
                if op == "-":
                    if _is_date(a) and isinstance(b, int) and not isinstance(b, bool):
                        return a - timedelta(days=b)
                    if isinstance(a, (date, datetime)) and isinstance(b, (date, datetime)):
                        delta = _to_datetime(a) - _to_datetime(b)
                        return delta.days if _is_date(a) and _is_date(b) \
                            else round(delta.total_seconds(), 6)
                    return a - b
                if op == "*":
                    return a * b
                if op == "/":
                    if b == 0:
                        return None
                    if isinstance(a, int) and isinstance(b, int):
                        q = abs(a) // abs(b)      # Postgres truncates toward zero
                        return q if (a >= 0) == (b >= 0) else -q
                    return a / b
                if op == "%":
                    if b == 0:
                        return None
                    if isinstance(a, int) and isinstance(b, int):
                        r = abs(a) % abs(b)      # Postgres: sign of the dividend
                        return r if a >= 0 else -r
                    return math.fmod(a, b)
                return None
            except (TypeError, ValueError):
                return None
        if tag == "neg":
            v = self._ev(node[1], ctx)
            if v is None or isinstance(v, bool) or not isinstance(v, (int, float)):
                return None
            return -v
        if tag == "isnull":
            v = self._ev(node[1], ctx)
            return (v is None) != node[2]
        if tag == "in":
            v = self._ev(node[1], ctx)
            if v is None:
                return None
            vals = []
            has_null = False
            for x in node[2]:
                ev = self._ev(x, ctx)
                if ev is None:
                    has_null = True
                    continue
                # Postgres coerces unknown-typed (string) literals to the left type.
                if isinstance(ev, str) and not isinstance(v, str):
                    ev = _lit_as(ev, v)
                    if ev is None:
                        has_null = True
                        continue
                vals.append(ev)
            if v in vals:
                res = True
            elif has_null:
                res = None
            else:
                res = False
            return (not res) if node[3] and res is not None else res
        if tag == "like":
            res = _like(self._ev(node[1], ctx), self._ev(node[2], ctx), node[4])
            return (not res) if node[3] and res is not None else res
        if tag == "between":
            v = self._ev(node[1], ctx)
            lo = self._ev(node[2], ctx)
            hi = self._ev(node[3], ctx)
            res = None if v is None else (_cmp(v, lo, ">=") is True and _cmp(v, hi, "<=") is True)
            return (not res) if node[4] and res is not None else res
        if tag == "and":
            a = self._ev(node[1], ctx)
            b = self._ev(node[2], ctx)
            if a is False or b is False:
                return False
            if a is None or b is None:
                return None
            return True
        if tag == "or":
            a = self._ev(node[1], ctx)
            b = self._ev(node[2], ctx)
            if a is True or b is True:
                return True
            if a is None or b is None:
                return None
            return False
        if tag == "not":
            v = self._ev(node[1], ctx)
            return None if v is None else (not v)
        if tag == "cast":
            return self._cast(self._ev(node[1], ctx), node[2])
        if tag == "case":
            parts, els = node[1:-1], node[-1]
            for j in range(0, len(parts), 2):
                if _truthy(self._ev(parts[j], ctx)) is True:
                    return self._ev(parts[j + 1], ctx)
            return self._ev(els, ctx)
        raise SqlError("parse_error", "unsupported expression")

    def _func(self, node, ctx: _Ctx):
        name, args, distinct = node[1], node[2], node[3]
        if name in AGG_FUNCS:
            if ctx.group is None:
                raise SqlError("parse_error",
                               f"aggregate function {name.lower()} must be used in a grouped query",
                               position=node[4])
            vals = []
            for r in ctx.group:
                if args and args[0][0] == "star":
                    vals.append(1)
                elif args:
                    v = self._ev(args[0], _Ctx(ctx.sources, r))
                    if v is not None:
                        vals.append(v)
            if distinct:
                vals = list(dict.fromkeys(vals))
            if name == "COUNT":
                return len(vals)
            if not vals:
                return None
            if name in ("SUM", "AVG"):
                for v in vals:
                    if isinstance(v, bool) or not isinstance(v, (int, float)):
                        raise SqlError("parse_error",
                                       f"function {name.lower()}(text) does not exist",
                                       position=node[4])
                return sum(vals) if name == "SUM" else sum(vals) / len(vals)
            return min(vals) if name == "MIN" else max(vals)
        vals = [self._ev(a, ctx) for a in args]
        _ARITY = {"NULLIF": (2, 2), "LOWER": (1, 1), "UPPER": (1, 1),
                  "LENGTH": (1, 1), "CHAR_LENGTH": (1, 1), "ABS": (1, 1),
                  "ROUND": (1, 2), "DATE": (1, 1)}
        if name in _ARITY:
            lo, hi = _ARITY[name]
            if len(args) < lo or len(args) > hi:
                want = str(lo) if lo == hi else f"{lo} to {hi}"
                raise SqlError("parse_error",
                               f"function {name.lower()} takes {want} argument"
                               f"{'s' if hi != 1 else ''}",
                               position=node[4])
        if name == "COALESCE":
            for v in vals:
                if v is not None:
                    return v
            return None
        if name == "NULLIF":
            return None if _cmp(vals[0], vals[1], "=") is True else vals[0]
        if name == "PG_SLEEP":
            return None
        if name in ("LOWER", "UPPER"):
            return None if vals[0] is None else getattr(str(vals[0]), name.lower())()
        if name == "LENGTH" or name == "CHAR_LENGTH":
            return None if vals[0] is None else len(str(vals[0]))
        if name == "ABS":
            v = vals[0]
            if v is None:
                return None
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise SqlError("parse_error",
                               f"invalid input syntax for type numeric: {_ser(v)!r}",
                               position=node[4])
            return abs(v)
        if name == "ROUND":
            v = vals[0]
            if v is None:
                return None
            if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                raise SqlError("parse_error",
                               f"invalid input syntax for type numeric: {_ser(v)!r}",
                               position=node[4])
            try:
                v = float(v) if isinstance(v, str) else v
            except ValueError:
                raise SqlError("parse_error",
                               f"invalid input syntax for type numeric: {vals[0]!r}",
                               position=node[4])
            nd = 0
            if len(vals) > 1:
                if vals[1] is None:
                    return None
                if isinstance(vals[1], bool) or not isinstance(vals[1], int):
                    raise SqlError("parse_error",
                                   f"invalid input syntax for type integer: {_ser(vals[1])!r}",
                                   position=node[4])
                nd = vals[1]
            # Postgres numeric ROUND: half away from zero (not Python banker's).
            q = Decimal(str(v)).quantize(Decimal(1).scaleb(-nd), rounding=ROUND_HALF_UP)
            return int(q) if nd <= 0 else float(q)
        if name == "DATE":
            v = vals[0]
            if v is None:
                return None
            if isinstance(v, datetime):
                return v.date()
            if isinstance(v, date):
                return v
            try:
                return date.fromisoformat(str(v)[:10])
            except ValueError:
                raise SqlError("parse_error",
                               f"invalid input syntax for type date: {str(v)[:64]!r}",
                               position=node[4])
        raise SqlError("parse_error", f"function {name.lower()}(...) does not exist", position=node[4])

    @staticmethod
    def _cast(v, typ):
        if v is None:
            return None
        try:
            if typ in ("date",):
                return v.date() if isinstance(v, datetime) else date.fromisoformat(str(v)[:10])
            if typ.startswith("timestamp"):
                return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))
            if typ in ("text", "varchar", "character varying", "char"):
                return _ser(v) if not isinstance(v, str) else v
            if typ in ("integer", "bigint", "smallint", "int", "int4", "int8"):
                if isinstance(v, bool):
                    return int(v)
                if isinstance(v, int):
                    return v
                if isinstance(v, float):
                    # Postgres CAST(float -> integer) rounds half away from zero.
                    return int(math.floor(v + 0.5)) if v >= 0 else int(math.ceil(v - 0.5))
                if isinstance(v, str):
                    try:
                        return int(v)
                    except ValueError:
                        try:
                            f = float(v)
                        except ValueError:
                            raise SqlError("parse_error",
                                           f"invalid input syntax for type {typ}: {v!r}")
                        return int(math.floor(f + 0.5)) if f >= 0 \
                            else int(math.ceil(f - 0.5))
                raise SqlError("parse_error",
                               f"invalid input syntax for type {typ}: {v!r}")
            if typ in ("numeric", "decimal", "double precision", "real"):
                return float(v)
        except (ValueError, TypeError):
            raise SqlError("parse_error", f"invalid input syntax for type {typ}: {v!r}")
        return v


def _sort_key(v):
    return (v is None, v)


_FUNC_HINTS = {
    "IFNULL": "use COALESCE", "ISNULL": "use COALESCE", "LEN": "use LENGTH",
    "DATEDIFF": "subtract the dates or use AGE", "DATE_FORMAT": "use TO_CHAR",
    "SUBSTR_INDEX": "use SPLIT_PART", "STR_TO_DATE": "use TO_TIMESTAMP",
    "YEAR": "use DATE_PART('year', ts) or EXTRACT", "MONTH": "use DATE_PART('month', ts)",
    "DAY": "use DATE_PART('day', ts)",
}
_DIALECT_HINTS = dict(_FUNC_HINTS)


if __name__ == "__main__":  # tiny smoke demo
    s = MockNL2SQLServer()
    print(s.db_list_tables("order"))
    print(s.sql_validate("SELECT status, COUNT(*) AS n FROM orders WHERE created_at >= DATE '2024-06-01' GROUP BY status"))
    print(s.sql_execute("SELECT status, COUNT(*) AS n FROM orders GROUP BY status ORDER BY n DESC", max_rows=3))
    print(s.sql_execute("SELECT contry FROM users"))
