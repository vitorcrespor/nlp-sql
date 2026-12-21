"""Conformance gate: run the 40 normative acceptance tests (spec section 6)
against the REAL PostgreSQL implementation instead of the mock.

The acceptance module looks up `MockNL2SQLServerV2` as a module global at
call time, so swapping it for a caching factory re-routes every test —
including the ones that build their own fixtures via make()/direct
constructors — to `PgNL2SQLServerV2`.  Identical constructor arguments share
one database instance (the base fixture is built once); distinct
`extra_tables` lists get their own.

Run: python -m unittest test_pg_conformance -v
"""

import atexit
import unittest

import test_v2_acceptance as acc
from pg_server import PgNL2SQLServerV2

_CACHE = []           # shared plain-base-fixture instance (at most one)


def _pg_factory(**kwargs):
    extra = kwargs.pop("extra_tables", None)
    # Only the plain base fixture is cached (setUp hits it 40x); anything with
    # custom fixtures or stateful kwargs (budget, timeout, cost block) is a
    # fresh instance so state never leaks between tests.
    cacheable = not kwargs and extra is None
    if cacheable and _CACHE:
        return _CACHE[0]
    srv = PgNL2SQLServerV2(extra_tables=extra, **kwargs)
    if cacheable:
        _CACHE.append(srv)
    return srv


acc.MockNL2SQLServerV2 = _pg_factory

import test_e2e_regression as e2e
e2e.MockNL2SQLServerV2 = _pg_factory


def _set_up(self):
    self.srv = _pg_factory()


def _tear_down(self):
    # roll back anything a test left open on the shared connection
    try:
        self.srv._conn.rollback()
    except Exception:
        pass


_SRC = {n: c for n, c in vars(acc).items()
        if isinstance(c, type) and issubclass(c, unittest.TestCase)
        and c.__module__ == acc.__name__}
_SRC.update((n, c) for n, c in vars(e2e).items()
            if isinstance(c, type) and issubclass(c, unittest.TestCase)
            and c.__module__ == e2e.__name__)

for _name, _cls in _SRC.items():
    _pgcls = type(("PG" if _cls.__module__ == acc.__name__ else "PGE2E") + _name,
                  (_cls,), {"setUp": _set_up, "tearDown": _tear_down})
    globals()[_pgcls.__name__] = _pgcls
del _name, _cls, _pgcls, _SRC   # loop vars would otherwise be picked up by the loader

if __name__ == "__main__":
    unittest.main()
