"""Offline tests: no network, no browser. Run with `python3 -m unittest discover -s tests`."""

import email.message
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import grafana_mcp as g  # noqa: E402

NOW = 1_800_000_000.0


class TimeParsing(unittest.TestCase):
    def test_relative(self):
        self.assertEqual(g.parse_time("now", now=NOW), NOW)
        self.assertEqual(g.parse_time("now-1h", now=NOW), NOW - 3600)
        self.assertEqual(g.parse_time("now - 30m", now=NOW), NOW - 1800)
        self.assertEqual(g.parse_time("now-2d", now=NOW), NOW - 172800)

    def test_absolute(self):
        self.assertEqual(g.parse_time(1700000000), 1700000000.0)
        self.assertEqual(g.parse_time("1700000000"), 1700000000.0)
        self.assertEqual(g.parse_time(1700000000123), 1700000000.123)
        self.assertEqual(g.parse_time("2023-11-14T22:13:20Z"), 1700000000.0)
        self.assertEqual(g.parse_time("2023-11-14T22:13:20"), 1700000000.0)  # naive = UTC

    def test_default_and_errors(self):
        self.assertEqual(g.parse_time(None, default="now-1m", now=NOW), NOW - 60)
        with self.assertRaises(ValueError):
            g.parse_time("yesterday")

    def test_duration(self):
        self.assertEqual(g.parse_duration("30s"), 30)
        self.assertEqual(g.parse_duration("5m"), 300)
        self.assertEqual(g.parse_duration("90"), 90)
        self.assertEqual(g.parse_duration(None, default=15), 15)
        with self.assertRaises(ValueError):
            g.parse_duration("soon")


class Cookies(unittest.TestCase):
    def test_parse_set_cookies(self):
        h = email.message.Message()
        h["Set-Cookie"] = "grafana_session=abc123; Path=/; HttpOnly"
        h["Set-Cookie"] = "grafana_session_expiry=1800000600; Path=/"
        self.assertEqual(g.parse_set_cookies(h), ("abc123", 1800000600))

    def test_no_cookies(self):
        self.assertEqual(g.parse_set_cookies(email.message.Message()), (None, None))

    def test_session_file_per_host(self):
        a = g.session_file_for("https://grafana-a.example.com")
        b = g.session_file_for("https://grafana-b.example.com/")
        self.assertNotEqual(a, b)
        self.assertTrue(a.endswith(os.path.join("sessions", "grafana-a.example.com.json")))
        self.assertTrue(g.session_file_for("http://localhost:3000").endswith("localhost_3000.json"))
        self.assertTrue(g.session_file_for("").endswith("default.json"))

    def test_domain_match(self):
        self.assertTrue(g.cookie_domain_matches("grafana.example.com", "grafana.example.com"))
        self.assertTrue(g.cookie_domain_matches(".example.com", "grafana.example.com"))
        self.assertFalse(g.cookie_domain_matches("evil.com", "grafana.example.com"))
        self.assertFalse(g.cookie_domain_matches("", "grafana.example.com"))


class Formatting(unittest.TestCase):
    def test_vector_with_common_labels(self):
        payload = {
            "status": "success",
            "data": {
                "resultType": "vector",
                "result": [
                    {"metric": {"job": "x", "pod": "a"}, "value": [NOW, "1"]},
                    {"metric": {"job": "x", "pod": "b"}, "value": [NOW, "0"]},
                ],
            },
        }
        out = g.format_prometheus(payload)
        self.assertIn('common labels: {job="x"}', out)
        self.assertIn('{pod="a"} = 1', out)
        self.assertIn('{pod="b"} = 0', out)

    def test_matrix_changes_only(self):
        payload = {
            "status": "success",
            "data": {
                "resultType": "matrix",
                "result": [{"metric": {"pod": "a"}, "values": [[NOW, "1"], [NOW + 30, "1"], [NOW + 60, "0"]]}],
            },
        }
        out = g.format_prometheus(payload, changes_only=True)
        self.assertEqual(out.count("="), 3)  # label + two changes
        self.assertIn("3 points, changes only", out)

    def test_query_error(self):
        out = g.format_prometheus({"status": "error", "errorType": "bad_data", "error": "parse error"})
        self.assertIn("bad_data", out)

    def test_log_frames(self):
        result = {
            "frames": [
                {
                    "schema": {"fields": [{"name": "timestamp", "type": "time"}, {"name": "pod_name"}, {"name": "message"}, {"name": "sort"}]},
                    "data": {"values": [[NOW * 1000 + 1000, NOW * 1000], ["p2", "p1"], ["second", "first"], ["x", "y"]]},
                }
            ]
        }
        lines = g.format_log_frames(result).splitlines()
        self.assertEqual(lines[0], "2 log lines (oldest first)")
        self.assertIn("pod_name=p1 | first", lines[1])
        self.assertIn("pod_name=p2 | second", lines[2])
        self.assertNotIn("sort=", lines[1])

    def test_truncate(self):
        old = g.MAX_OUTPUT
        g.MAX_OUTPUT = 10
        try:
            self.assertIn("truncated", g.truncate("x" * 50))
        finally:
            g.MAX_OUTPUT = old


class Protocol(unittest.TestCase):
    def test_initialize_echoes_version(self):
        r = g.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertIn("tools", r["result"]["capabilities"])

    def test_notification_has_no_response(self):
        self.assertIsNone(g.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_tools_list_is_serialisable(self):
        r = g.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertIn("prometheus_query_range", names)
        json.dumps(r)  # no handler functions leak into the response

    def test_unknown_tool_and_method(self):
        r = g.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope"}})
        self.assertEqual(r["error"]["code"], -32602)
        r = g.handle_message({"jsonrpc": "2.0", "id": 4, "method": "nope"})
        self.assertEqual(r["error"]["code"], -32601)

    def test_api_get_rejects_non_api_paths(self):
        r = g.handle_message({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "grafana_api_get", "arguments": {"path": "/logout"}}})
        self.assertTrue(r["result"]["isError"])
        self.assertIn("/api/", r["result"]["content"][0]["text"])

    def test_missing_argument_is_tool_error(self):
        r = g.handle_message({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "prometheus_query", "arguments": {}}})
        self.assertTrue(r["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
