"""Helper fault-injection tests. Native product acceptance is recorded separately."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SCRIPT = Path(__file__).resolve().parents[1] / "candlescope-local-assistant/scripts/local_mcp.py"


class ClientTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.mutations = 0
        self.closed = 0
        self.mode = "control"
        self.fault = None
        self.view = {"windowId": "test-window", "viewId": "test-view", "revision": "rev-1",
                     "kind": "replay", "session": {"interval": "1m"}, "chartType": "candlestick",
                     "replay": {"state": "PAUSED", "busy": False}}
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, code, value=None, **headers):
                self.send_response(code)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if value is not None:
                    self.wfile.write(json.dumps(value).encode())

            def do_DELETE(self):
                owner.closed += 1
                self.send(204)

            def do_POST(self):
                if owner.fault == "redirect":
                    self.send(302, Location="http://example.invalid/mcp")
                    return
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.calls.append(message)
                if message["method"] == "initialize":
                    self.send(200, {"jsonrpc": "2.0", "id": message["id"], "result": {"protocolVersion": "2025-06-18"}},
                              **{"Mcp-Session-Id": "local-test-session"})
                    return
                if message["method"] == "notifications/initialized":
                    self.send(202)
                    return
                if message["method"] == "tools/list":
                    names = ["candlescope_list_views", "candlescope_read_view"]
                    if owner.mode == "control":
                        names += ["candlescope_set_chart", "candlescope_replay_control"]
                    result = {"tools": [{"name": name} for name in names]}
                else:
                    params = message["params"]
                    if params["name"] == "candlescope_list_views":
                        data = {"views": [owner.view]}
                    elif params["name"] == "candlescope_read_view":
                        if owner.fault == "lost-readback" and owner.mutations:
                            self.send(500)
                            return
                        if owner.fault == "view-replaced" and owner.mutations:
                            owner.view["kind"] = "market"
                            owner.view["replay"] = None
                        data = owner.view
                    else:
                        owner.mutations += 1
                        args = params["arguments"]
                        owner.view["revision"] = "rev-2"
                        if "interval" in args:
                            owner.view["session"]["interval"] = args["interval"]
                        if owner.fault == "lost-receipt":
                            self.send(500)
                            return
                        if owner.fault == "window-closed":
                            result = {"structuredContent": {"code": "CONTROL_WINDOW_CLOSED"}, "isError": True}
                            self.send(200, {"jsonrpc": "2.0", "id": message["id"], "result": result})
                            return
                        if owner.fault == "truncated-receipt":
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Transfer-Encoding", "chunked")
                            self.end_headers()
                            # A chunk that promises 4096 bytes and is cut off raises http.client.IncompleteRead.
                            self.wfile.write(b'1000\r\n{"jsonrpc": "2.0"')
                            self.wfile.flush()
                            self.close_connection = True
                            return
                        data = {"view": owner.view, "affectedViews": ["test-view"], "operationId": args["operationId"]}
                    result = {"structuredContent": data, "isError": False}
                self.send(200, {"jsonrpc": "2.0", "id": message["id"], "result": result})

        Handler.protocol_version = "HTTP/1.1"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.temp = tempfile.TemporaryDirectory()
        self.config = Path(self.temp.name) / "private.json"
        self.url = f"http://127.0.0.1:{self.server.server_port}/mcp"
        self.write_config(self.url)

    def write_config(self, url):
        self.config.write_text(json.dumps({"mcpServers": {"candlescope": {"url": url,
                               "headers": {"Authorization": "Bearer test-secret-never-print-12345"}}}}))
        self.config.chmod(0o600)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.temp.cleanup()

    def run_client(self, command, revision="rev-1"):
        args = [sys.executable, str(SCRIPT), "--config", str(self.config), command]
        if command != "views":
            args += ["--window", "test-window", "--view", "test-view"]
        if command in {"set-chart", "replay"}:
            args += ["--expected-revision", revision]
            args += ["--interval", "5m"] if command == "set-chart" else ["--action", "next_bar"]
        env = {**os.environ, "HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1", "NO_PROXY": "", "no_proxy": ""}
        result = subprocess.run(args, text=True, capture_output=True, env=env, timeout=5)
        self.assertNotIn("test-secret", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(result.stderr, "")
        return result.returncode, json.loads(result.stdout)

    def test_read_bypasses_proxy_without_mutation_and_closes_session(self):
        code, result = self.run_client("read")
        self.assertEqual(code, 0)
        self.assertEqual(result["result"]["revision"], "rev-1")
        self.assertEqual(self.mutations, 0)
        self.assertEqual(self.closed, 1)

    def test_window_closed_after_dispatch_is_unknown_and_not_resent(self):
        self.view["replay"]["state"] = "PAUSED"
        self.fault = "window-closed"
        code, result = self.run_client("replay")
        self.assertEqual((code, result["error"], result["outcome"]), (2, "CONTROL_WINDOW_CLOSED", "unknown"))
        self.assertIn("observed", result)
        self.assertEqual(self.mutations, 1)

    def test_truncated_mutation_reply_is_unknown_without_traceback(self):
        self.fault = "truncated-receipt"
        code, result = self.run_client("set-chart")
        self.assertEqual((code, result["outcome"]), (2, "unknown"))
        self.assertEqual(self.mutations, 1)

    def test_read_only_never_sends_mutation(self):
        self.mode = "read"
        code, result = self.run_client("set-chart")
        self.assertEqual((code, result["error"]), (2, "CONTROL_PERMISSION_REQUIRED"))
        self.assertEqual(self.mutations, 0)

    def test_stale_revision_does_not_silently_refresh_and_write(self):
        code, result = self.run_client("set-chart", "old-rev")
        self.assertEqual((code, result["error"]), (2, "CONTROL_REVISION_CONFLICT"))
        self.assertEqual(self.mutations, 0)

    def test_change_verified_after_single_mutation(self):
        code, result = self.run_client("set-chart")
        self.assertEqual(code, 0)
        self.assertEqual(self.mutations, 1)
        self.assertEqual(result["observed"]["session"]["interval"], "5m")

    def test_lost_replay_receipt_does_not_repeat_advance(self):
        self.fault = "lost-receipt"
        code, result = self.run_client("replay")
        self.assertEqual(code, 2)
        self.assertEqual(result["outcome"], "unknown")
        self.assertEqual(self.mutations, 1)
        self.assertEqual(result["observed"]["revision"], "rev-2")

    def test_committed_change_with_failed_readback_is_not_reported_unapplied(self):
        self.fault = "lost-readback"
        code, result = self.run_client("set-chart")
        self.assertEqual((code, result["outcome"]), (2, "committed"))
        self.assertEqual(self.mutations, 1)
        self.assertIn("receipt", result)

    def test_running_or_busy_replay_requires_explicit_pause_or_wait(self):
        for state, busy, error in [("PLAYING", False, "PAUSED_REPLAY_REQUIRED"), ("PAUSED", True, "REPLAY_CONTROL_BUSY")]:
            self.view["replay"] = {"state": state, "busy": busy}
            code, result = self.run_client("replay")
            self.assertEqual((code, result["error"]), (2, error))
        self.assertEqual(self.mutations, 0)

    def test_view_replaced_after_step_reports_committed_without_crashing(self):
        self.fault = "view-replaced"
        code, result = self.run_client("replay")
        self.assertEqual((code, result["outcome"], result["error"]), (2, "committed", "READBACK_CHANGED"))
        self.assertEqual(self.mutations, 1)
        self.assertEqual(result["observed"]["kind"], "market")

    def test_market_view_cannot_be_advanced_as_replay(self):
        self.view["kind"] = "market"
        code, result = self.run_client("replay")
        self.assertEqual((code, result["error"]), (2, "NOT_A_REPLAY_VIEW"))
        self.assertEqual(self.mutations, 0)

    def test_nonlocal_endpoints_rejected_before_network(self):
        for url in ["https://example.invalid/mcp", "http://localhost:1234/mcp", self.url + "?token=x", "http://user@127.0.0.1:1234/mcp"]:
            self.write_config(url)
            code, result = self.run_client("views")
            self.assertEqual((code, result["error"]), (2, "LOCAL_ENDPOINT_REQUIRED"))
        self.assertEqual(self.calls, [])

    def test_redirect_is_not_followed(self):
        self.fault = "redirect"
        code, result = self.run_client("views")
        self.assertEqual((code, result["error"]), (2, "MCP_HTTP_302"))


if __name__ == "__main__":
    unittest.main()
