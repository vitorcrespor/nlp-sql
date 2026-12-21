"""Transport tests for mcp_server.py: spawn the real stdio server as a
subprocess and speak newline-delimited JSON-RPC 2.0 to it.

Covers: initialize handshake, notifications, tools/list schemas, all four
tools end-to-end (envelope returned verbatim as content[0].text, isError =
not ok), unknown method, malformed JSON, and clean EOF shutdown.
"""

import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


class McpClient:
    def __init__(self, env_extra=None):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.update(env_extra or {})
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "mcp_server.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, text=True, encoding="utf-8")

    def send(self, obj):
        self.proc.stdin.write(json.dumps(obj) + "\n")
        self.proc.stdin.flush()

    def send_raw(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def recv(self):
        line = self.proc.stdout.readline()
        if not line:
            return None
        return json.loads(line)

    def call(self, method, params=None, req_id=None):
        if req_id is None:
            req_id = method
        self.send({"jsonrpc": "2.0", "id": req_id, "method": method,
                   **({"params": params} if params is not None else {})})
        return self.recv()

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        rc = self.proc.wait(timeout=60)
        try:
            self.proc.stdout.close()
        except Exception:
            pass
        return rc

    def drain_stderr(self):
        """Read (and close) the server's stderr log stream."""
        data = self.proc.stderr.read()
        try:
            self.proc.stderr.close()
        except Exception:
            pass
        return data


class TestMockTransport(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.cli = McpClient({"NL2SQL_BACKEND": "mock",
                             "NL2SQL_LOG_LEVEL": "info"})

    @classmethod
    def tearDownClass(cls):
        rc = cls.cli.close()
        cls.exit_code = rc

    def test_01_initialize_handshake(self):
        r = self.cli.call("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}})
        self.assertEqual(r["id"], "initialize")
        self.assertIn("result", r)
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(r["result"]["serverInfo"]["name"], "nl2sql-tools")
        self.assertIn("tools", r["result"]["capabilities"])

    def test_02_initialized_notification_gets_no_response(self):
        self.cli.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        # a notification must not produce a response; the next request's
        # answer must be its own
        r = self.cli.call("ping")
        self.assertEqual(r["result"], {})

    def test_03_tools_list_schemas(self):
        r = self.cli.call("tools/list")
        tools = r["result"]["tools"]
        self.assertEqual([t["name"] for t in tools],
                         ["db_list_tables", "db_describe_table",
                          "sql_validate", "sql_execute"])
        by = {t["name"]: t for t in tools}
        self.assertEqual(by["db_describe_table"]["inputSchema"]["required"],
                         ["table"])
        self.assertEqual(by["sql_execute"]["inputSchema"]["required"],
                         ["query"])
        self.assertEqual(
            by["sql_validate"]["inputSchema"]["properties"]["queries"]
            ["maxItems"], 20)
        self.assertTrue(by["db_list_tables"]["annotations"]["readOnlyHint"])

    def test_04_tool_call_envelope_verbatim(self):
        r = self.cli.call("tools/call", {
            "name": "db_list_tables", "arguments": {"keyword": "order"}})
        res = r["result"]
        self.assertFalse(res["isError"])
        env = json.loads(res["content"][0]["text"])
        self.assertTrue(env["ok"])
        self.assertEqual(env["database"], "analytics-replica")
        self.assertGreater(env["total_matches"], 0)

    def test_05_validate_and_execute(self):
        r = self.cli.call("tools/call", {
            "name": "sql_validate",
            "arguments": {"query": "SELECT count(*) FROM public.orders"}})
        env = json.loads(r["result"]["content"][0]["text"])
        self.assertTrue(env["ok"])
        self.assertEqual(env["cost"]["level"], "warn")
        self.assertEqual(env["tables_referenced"], ["public.orders"])

        r = self.cli.call("tools/call", {
            "name": "sql_execute",
            "arguments": {"query": "SELECT status, COUNT(*) AS n "
                                   "FROM public.orders GROUP BY 1",
                          "max_rows": 5}})
        res = r["result"]
        self.assertFalse(res["isError"])
        env = json.loads(res["content"][0]["text"])
        self.assertTrue(env["ok"])
        self.assertEqual(env["columns"], ["status", "n"])
        self.assertLessEqual(env["row_count"], 5)

    def test_06_tool_error_is_result_not_protocol_error(self):
        r = self.cli.call("tools/call", {
            "name": "sql_execute",
            "arguments": {"query": "DELETE FROM public.orders"}})
        res = r["result"]
        self.assertTrue(res["isError"])      # tool-level failure signal
        env = json.loads(res["content"][0]["text"])
        self.assertFalse(env["ok"])
        self.assertEqual(env["error"]["code"], "not_select")

    def test_07_batch_validate(self):
        r = self.cli.call("tools/call", {
            "name": "sql_validate",
            "arguments": {"queries": ["SELECT 1", "SELECT bad FROM nowhere"]}})
        env = json.loads(r["result"]["content"][0]["text"])
        self.assertTrue(env["ok"])
        self.assertEqual(len(env["results"]), 2)
        self.assertTrue(env["results"][0]["ok"])
        self.assertEqual(env["results"][1]["error"]["code"], "unknown_table")

    def test_08_unknown_method(self):
        r = self.cli.call("resources/list")
        self.assertEqual(r["error"]["code"], -32601)

    def test_09_malformed_json(self):
        self.cli.send_raw("{not json")
        r = self.recv_or_fail()
        self.assertEqual(r["error"]["code"], -32700)

    def test_10_clean_eof_shutdown(self):
        rc = self.cli.close()
        self.assertEqual(rc, 0)

    def recv_or_fail(self):
        line = self.cli.proc.stdout.readline()
        self.assertTrue(line, "expected a response line")
        return json.loads(line)


class TestStderrLogging(unittest.TestCase):
    """One JSON log line per tool call on stderr; never any result rows."""

    def test_log_lines_match_calls(self):
        cli = McpClient({"NL2SQL_BACKEND": "mock"})
        try:
            cli.call("initialize", {})
            cli.call("tools/call", {"name": "sql_execute",
                                    "arguments": {"query": "SELECT 1"}})
            cli.call("tools/call", {"name": "sql_execute",
                                    "arguments": {"query": "SELECT id "
                                                           "FROM public.orders",
                                                  "max_rows": 3}})
        finally:
            cli.close()
        err = cli.drain_stderr()
        lines = [json.loads(l) for l in err.splitlines() if l.strip()]
        calls = [l for l in lines if l.get("event") == "tool_call"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["tool"], "sql_execute")
        self.assertEqual(calls[0]["row_count"], 1)
        self.assertEqual(calls[1]["row_count"], 3)
        # rows are never logged
        self.assertNotIn("1339", err)
        self.assertTrue(all("rows" not in l for l in calls))


if __name__ == "__main__":
    unittest.main()
