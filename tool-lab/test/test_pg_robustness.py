"""Robustness tests for the real-PostgreSQL server (pg_server.py):

- dsn mode: connect to an existing database without the fixture; close()
  drops nothing (the fixture instance must keep working afterwards).
- connection-drop recovery: the backend session is killed server-side; the
  next tool call reconnects once and returns a valid envelope.
- envelope integrity after a dead connection in the catalog tools.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pg_server import PgNL2SQLServerV2, _conn_class  # noqa: E402


class TestDsnMode(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # a fixture instance provides a live database to point the dsn-mode
        # instance at (as the same least-privilege role)
        cls.fixture_srv = PgNL2SQLServerV2()
        cls.dsn = PgNL2SQLServerV2._uri(cls.fixture_srv._db,
                                         cls.fixture_srv._role)

    @classmethod
    def tearDownClass(cls):
        cls.fixture_srv.close()

    def test_1_dsn_mode_lists_and_executes(self):
        srv = PgNL2SQLServerV2(dsn=self.dsn, database_id="external-prod")
        try:
            r = srv.db_list_tables()
            self.assertTrue(r["ok"])
            self.assertEqual(r["database"], "external-prod")
            names = {t["table"] for t in r["tables"]}
            self.assertIn("orders", names)
            # admin_audit is ungranted in the fixture role's view: hidden
            self.assertNotIn("admin_audit", names)

            e = srv.sql_execute(query="SELECT COUNT(*) AS n FROM public.orders")
            self.assertTrue(e["ok"])
            self.assertEqual(e["rows"][0][0], 3000)
        finally:
            srv.close()          # must drop nothing

    def test_2_fixture_survives_dsn_close(self):
        # close() in dsn mode must not have dropped the shared fixture db
        r = self.fixture_srv.sql_execute(query="SELECT COUNT(*) AS n "
                                               "FROM public.order_items")
        self.assertTrue(r["ok"])


class TestConnectionRecovery(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.srv = PgNL2SQLServerV2()

    @classmethod
    def tearDownClass(cls):
        cls.srv.close()

    def _terminate_backend(self):
        import psycopg2
        admin = psycopg2.connect(PgNL2SQLServerV2._uri("postgres"))
        admin.autocommit = True
        ac = admin.cursor()
        ac.execute("SELECT pg_terminate_backend(%s)",
                   (self.srv._conn.get_backend_pid(),))
        admin.close()

    def test_1_execute_recovers_after_backend_termination(self):
        r = self.srv.sql_execute(query="SELECT 1")
        self.assertTrue(r["ok"])
        self._terminate_backend()
        # the next call must reconnect once and succeed, not brick
        r = self.srv.sql_execute(query="SELECT COUNT(*) AS n FROM public.users")
        self.assertTrue(r["ok"])
        self.assertEqual(r["rows"][0][0], 500)

    def test_2_list_tables_recovers_after_backend_termination(self):
        self._terminate_backend()
        r = self.srv.db_list_tables(keyword="users")
        self.assertTrue(r["ok"])
        self.assertEqual(r["tables"][0]["table"], "users")

    def test_3_describe_recovers_after_backend_termination(self):
        self._terminate_backend()
        r = self.srv.db_describe_table(table="public.orders")
        self.assertTrue(r["ok"])
        self.assertEqual([c["name"] for c in r["columns"]],
                         ["id", "user_id", "status", "total_cents", "created_at"])

    def test_4_conn_class_classifier(self):
        import psycopg2
        class Fake(Exception):
            pass
        self.assertFalse(_conn_class(Fake()))                 # no pgcode, not operational
        e = psycopg2.OperationalError("server closed the connection")
        self.assertTrue(_conn_class(e))                       # conn-level, no pgcode
        e2 = psycopg2.errors.QueryCanceled()                  # 57014: timeout, NOT conn-class
        self.assertFalse(_conn_class(e2))


if __name__ == "__main__":
    unittest.main()
