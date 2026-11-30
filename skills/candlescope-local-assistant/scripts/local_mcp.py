#!/usr/bin/env python3
"""Small, local-only CandleScope MCP client. Python 3.10+, standard library only."""
import argparse
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

PROTOCOL = "2025-06-18"
LIMIT = 2 * 1024 * 1024
UNCERTAIN_TOOL_ERRORS = {"CONTROL_OUTCOME_UNKNOWN_READ_VIEW", "CONTROL_REQUEST_FAILED",
                         "CONTROL_WINDOW_CLOSED", "CONTROL_VIEW_REPLACED"}


class Failure(Exception):
    def __init__(self, code, uncertain=False):
        self.code = code
        self.uncertain = uncertain


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def connection(config):
    try:
        if config:
            value = json.loads(Path(config).read_text(encoding="utf-8"))
            server = value["mcpServers"]["candlescope"]
            url = server["url"]
            auth = server["headers"]["Authorization"]
        else:
            url = os.environ.get("CANDLESCOPE_MCP_URL", "")
            auth = "Bearer " + os.environ.get("CANDLESCOPE_MCP_TOKEN", "")
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme != "http" or parts.hostname != "127.0.0.1"
                or parts.username or parts.password or not parts.port
                or parts.path != "/mcp" or parts.query or parts.fragment
                or parts.netloc != f"127.0.0.1:{parts.port}"):
            raise Failure("LOCAL_ENDPOINT_REQUIRED")
        if not isinstance(auth, str) or not re.fullmatch(r"Bearer [A-Za-z0-9_-]{20,256}", auth):
            raise Failure("VALID_LOCAL_CREDENTIAL_REQUIRED")
        return url, auth
    except Failure:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise Failure("INVALID_CONNECTION_CONFIG") from None


class Client:
    def __init__(self, url, auth):
        self.url = url
        self.headers = {"Authorization": auth, "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream"}
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        self.seq = 0

    def request(self, method, params=None, notification=False):
        self.seq += 1
        message = {"jsonrpc": "2.0", "method": method}
        if not notification:
            message["id"] = self.seq
        if params is not None:
            message["params"] = params
        request = urllib.request.Request(self.url, data=json.dumps(message).encode(), headers=self.headers, method="POST")
        try:
            with self.opener.open(request, timeout=22) as response:
                if method == "initialize":
                    session = response.headers.get("Mcp-Session-Id")
                    if not session or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", session):
                        raise Failure("INVALID_MCP_SESSION")
                    self.headers["Mcp-Session-Id"] = session
                raw = response.read(LIMIT + 1)
                if len(raw) > LIMIT:
                    raise Failure("MCP_RESULT_TOO_LARGE", True)
                if notification and response.status == 202:
                    return None
                value = json.loads(raw)
                if not isinstance(value, dict) or value.get("id") != self.seq or value.get("jsonrpc") != "2.0":
                    raise Failure("INVALID_MCP_RESPONSE", True)
                if "error" in value:
                    code = value["error"].get("code") if isinstance(value["error"], dict) else None
                    raise Failure("MCP_RPC_ERROR", code not in {-32600, -32601, -32602})
                if not isinstance(value.get("result"), dict):
                    raise Failure("INVALID_MCP_RESULT", True)
                return value["result"]
        except urllib.error.HTTPError as error:
            raise Failure(f"MCP_HTTP_{error.code}", error.code >= 500) from None
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
            # Includes IncompleteRead: a truncated reply to a sent request may follow a committed change.
            raise Failure("MCP_CONNECTION_OR_RESPONSE_FAILED", True) from None

    def connect(self):
        value = self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                            "clientInfo": {"name": "candlescope-local-assistant", "version": "0.2.1"}})
        if value.get("protocolVersion") != PROTOCOL:
            raise Failure("UNSUPPORTED_MCP_PROTOCOL")
        self.headers["MCP-Protocol-Version"] = PROTOCOL
        self.request("notifications/initialized", notification=True)

    def call(self, name, args):
        result = self.request("tools/call", {"name": name, "arguments": args})
        data = result.get("structuredContent")
        if data is None:
            try:
                data = json.loads(result["content"][0]["text"])
            except (KeyError, IndexError, TypeError, ValueError):
                raise Failure("INVALID_TOOL_RESULT", True) from None
        if not isinstance(data, dict):
            raise Failure("INVALID_TOOL_RESULT", True)
        if result.get("isError"):
            code = data.get("code", "MCP_TOOL_ERROR")
            code = code if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,80}", code) else "MCP_TOOL_ERROR"
            # The window or view can go away after the app dispatched the change, so these are not proof it was not applied.
            raise Failure(code, code in UNCERTAIN_TOOL_ERRORS)
        return data

    def close(self):
        if "Mcp-Session-Id" in self.headers:
            try:
                request = urllib.request.Request(self.url, headers=self.headers, method="DELETE")
                with self.opener.open(request, timeout=3):
                    pass
            except (urllib.error.URLError, OSError):
                pass


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", help="Private JSON copied from CandleScope Settings → AI MCP")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("views")
    for command in ("read", "set-chart", "replay"):
        cmd = sub.add_parser(command)
        cmd.add_argument("--window", required=True)
        cmd.add_argument("--view", required=True)
        if command != "read":
            cmd.add_argument("--expected-revision", required=True)
        if command == "set-chart":
            cmd.add_argument("--interval")
            cmd.add_argument("--chart-type")
        if command == "replay":
            cmd.add_argument("--action", choices=("pause", "next_bar"), required=True)
    return p


def run(args):
    client = None
    target = None
    operation = None
    sent = False
    confirmed = False
    receipt = None
    observed = None
    try:
        client = Client(*connection(args.config))
        client.connect()
        available = {tool["name"] for tool in client.request("tools/list").get("tools", [])}
        name = {"views": "candlescope_list_views", "read": "candlescope_read_view",
                "set-chart": "candlescope_set_chart", "replay": "candlescope_replay_control"}[args.command]
        if name not in available:
            raise Failure("CONTROL_PERMISSION_REQUIRED" if args.command in {"set-chart", "replay"} else "TOOL_UNAVAILABLE")
        if args.command == "views":
            return {"ok": True, "result": client.call(name, {})}, 0
        target = {"windowId": args.window, "viewId": args.view}
        before = client.call("candlescope_read_view", target)
        if args.command == "read":
            return {"ok": True, "result": before}, 0
        if before.get("revision") != args.expected_revision:
            raise Failure("CONTROL_REVISION_CONFLICT")
        params = {**target, "expectedRevision": args.expected_revision, "operationId": str(uuid.uuid4())}
        operation = params["operationId"]
        if args.command == "set-chart":
            if not args.interval and not args.chart_type:
                raise Failure("CHART_CHANGE_REQUIRED")
            if args.interval:
                params["interval"] = args.interval
            if args.chart_type:
                params["chartType"] = args.chart_type
        else:
            replay = before.get("replay")
            if before.get("kind") != "replay" or not replay:
                raise Failure("NOT_A_REPLAY_VIEW")
            if replay.get("busy"):
                raise Failure("REPLAY_CONTROL_BUSY")
            if args.action == "next_bar" and replay.get("state") != "PAUSED":
                raise Failure("PAUSED_REPLAY_REQUIRED")
            params["action"] = args.action
        sent = True
        receipt = client.call(name, params)
        confirmed = True
        observed = client.call("candlescope_read_view", target)
        if args.command == "set-chart":
            if ((args.interval and observed.get("session", {}).get("interval") != args.interval)
                    or (args.chart_type and observed.get("chartType") != args.chart_type)):
                raise Failure("READBACK_CHANGED")
        elif (observed.get("replay") or {}).get("state") not in {"PAUSED", "ENDED"}:
            raise Failure("READBACK_CHANGED")
        return {"ok": True, "operationId": operation, "receipt": receipt, "observed": observed}, 0
    except Failure as error:
        outcome = "committed" if confirmed else "unknown" if sent and error.uncertain else "not_applied"
        result = {"ok": False, "error": error.code, "outcome": outcome}
        if operation:
            result["operationId"] = operation
        if receipt is not None:
            result["receipt"] = receipt
        if observed is not None:
            result["observed"] = observed
        if sent and error.uncertain and not confirmed:
            result["guidance"] = "Read the target to reconcile; do not repeat replay automatically. Operation IDs are session-local."
            try:
                result["observed"] = client.call("candlescope_read_view", target)
            except Failure:
                result["reconciliation"] = "unavailable"
        return result, 2
    finally:
        if client:
            client.close()


if __name__ == "__main__":
    result, status = run(parser().parse_args())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(status)
