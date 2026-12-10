import argparse
import hmac
import json
import os
import re
import socket
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from replay.deterministic_proxy import Recorder
from backend import storage, dashboard
from uuid import uuid4
from backend.systemone import decision_advice, UpstreamUnavailable
from backend.config import LIMIT, PORT
from gateway.mcp_proxy import Denied, Proxy
from gateway.http_adapter import HttpTool, trace_header


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def end_headers(self):
        origin = self.headers.get("Origin")
        self.send_header("Vary", "Origin")
        if origin in self.server.origins:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header(
                "Access-Control-Allow-Headers",
                "Authorization,Content-Type,X-TraceForge-Capability,Idempotency-Key,traceparent",
            )
        super().end_headers()

    def do_OPTIONS(self):
        self.send_json(
            200 if self.headers.get("Origin") in self.server.origins else 403, {}
        )

    def send_json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def operator(self):
        key = self.server.operator_key
        supplied = self.headers.get("Authorization", "")
        if not key or not hmac.compare_digest(
            supplied.encode(), ("Bearer " + key).encode()
        ):
            raise Denied("OPERATOR_REQUIRED")

    def do_GET(self):
        try:
            if self.path == "/api/v1/approvals":
                self.operator()
                with closing(storage.connect(self.server.db_path)) as db:
                    records = db.execute("""SELECT workflow_id,input_hash AS request_id,payload_json,created_at
                        FROM event_log e WHERE event_type='HITL_APPROVAL_REQUIRED' AND NOT EXISTS
                        (SELECT 1 FROM event_log a WHERE a.input_hash=e.input_hash AND a.event_type='APPROVAL_GRANTED')
                        ORDER BY id DESC LIMIT 100""")
                    return self.send_json(200, [dict(r) for r in records])
            if self.path in (
                "/healthz",
                "/api/v1/recordings",
                "/api/v1/events",
                "/api/v1/security/events",
                "/api/v1/eval-runs",
                "/api/v1/finops/summary",
            ) or self.path.startswith("/api/v1/eval-runs/"):
                try:
                    return self.send_json(
                        200, dashboard.read(self.server.db_path, self.path)
                    )
                except LookupError:
                    return self.send_json(404, {})
            path = "/api/v1/traces"
            if self.path == path:
                return self.send_json(200, storage.query(self.server.db_path))
            if self.path.startswith(path + "/"):
                result = storage.query(self.server.db_path, self.path[len(path) + 1 :])
                if result:
                    return self.send_json(200, result)
            self.send_json(404, {})
        except Denied as exc:
            self.send_json(403, {"error": exc.code})
        except ValueError:
            self.send_json(400, {})
        except sqlite3.Error:
            self.send_json(503, {})

    def oversized(self, length):
        self.send_json(413, {"error": "request too large"})
        self.wfile.flush()
        try:
            self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 0.25
            remaining = min(length, LIMIT * 2)
            while remaining and (timeout := deadline - time.monotonic()) > 0:
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(min(remaining, 16384))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def do_POST(self):
        try:
            if (
                self.headers.get_content_type() != "application/json"
                or self.headers.get("Content-Encoding", "identity") != "identity"
            ):
                return self.send_json(415, {})
            if (
                self.headers.get("Transfer-Encoding")
                or len(self.headers.get_all("Content-Length", [])) != 1
            ):
                return self.send_json(400, {})
            length = int(self.headers["Content-Length"])
            if length < 0:
                raise ValueError()
            if length > LIMIT:
                return self.oversized(length)
            self.connection.settimeout(3)
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError()
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError()
            if self.path == "/v1/decision-advice" and self.server.systemone_url:
                return self.send_json(
                    200, decision_advice(self.server.systemone_url, body)
                )
            fork = re.fullmatch(r"/api/v1/traces/([0-9a-f]{32})/fork-replay", self.path)
            if fork:
                self.operator()
                capability = self.headers.get("X-TraceForge-Capability", "")

                def readonly_call(name, args):
                    return self.server.proxy.call(
                        capability, name, args, readonly_required=True
                    )

                try:
                    steps = self.server.recorder.fork(
                        fork[1],
                        body["start_step"],
                        body.get("changes", {}),
                        readonly_call,
                        body.get("strategy", "full"),
                    )
                except LookupError as exc:
                    if isinstance(exc, KeyError):
                        raise
                    return self.send_json(404, {"error": "unknown recording"})
                return self.send_json(200, {"steps": steps})
            if self.path == "/v1/traces":
                storage.ingest(
                    self.server.db_path,
                    body,
                    self.headers.get("traceparent", ""),
                    self.server.capture,
                )
                return self.send_json(200, {})
            if self.path == "/api/v1/capabilities":
                self.operator()
                token = self.server.proxy.issue(**body)
                return self.send_json(200, {"token": token})
            if self.path == "/api/v1/approvals":
                self.operator()
                self.server.proxy.approve(body["request_id"])
                return self.send_json(200, {"approved": True})
            if (
                self.path == "/mcp"
                and body.get("jsonrpc") == "2.0"
                and body.get("method") == "tools/call"
            ):
                p = body["params"]
                header = self.headers.get("traceparent", "")
                trace, parent = storage.context(header)
                started = time.time_ns()
                try:
                    auth = self.headers.get("Authorization", "")
                    if not auth.startswith("Bearer "):
                        raise Denied("INVALID_CAPABILITY")
                    header = self.headers.get("traceparent", "")
                    storage.context(header)
                    previous = trace_header.set(header)
                    try:
                        result = self.server.proxy.call(
                            auth[7:],
                            p["name"],
                            p.get("arguments", {}),
                            self.headers.get("Idempotency-Key"),
                        )
                    finally:
                        trace_header.reset(previous)
                    if header and self.server.capture:
                        self.server.recorder.record(
                            storage.context(header)[0],
                            "tool",
                            {"name": p["name"], "arguments": p.get("arguments", {})},
                            result,
                        )
                    rpc = {
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(result)}],
                            "structuredContent": result,
                        }
                    }
                except Denied as exc:
                    rpc = {
                        "error": {
                            "code": -32001,
                            "message": exc.code,
                            "data": {"request_id": exc.request_id},
                        }
                    }
                if trace:
                    denied = "error" in rpc
                    tainted = (
                        rpc["error"]["message"] == "HITL_APPROVAL_REQUIRED"
                        if denied
                        else bool(result.get("tainted"))
                    )
                    span = {
                        "traceId": trace,
                        "parentSpanId": parent,
                        "spanId": uuid4().hex[:16],
                        "name": p["name"],
                        "startTimeUnixNano": str(started),
                        "endTimeUnixNano": str(time.time_ns()),
                        "status": {"code": 2 if denied else 1},
                        "attributes": [
                            {
                                "key": "gen_ai.operation.name",
                                "value": {"stringValue": "execute_tool"},
                            },
                            {
                                "key": "gen_ai.tool.name",
                                "value": {"stringValue": p["name"]},
                            },
                            {"key": "tainted", "value": {"boolValue": tainted}},
                        ],
                        "events": [
                            {
                                "name": "gateway.result",
                                "attributes": [
                                    {
                                        "key": "summary",
                                        "value": {
                                            "stringValue": json.dumps(
                                                rpc, ensure_ascii=False
                                            )
                                        },
                                    }
                                ],
                            }
                        ],
                    }
                    storage.ingest(
                        self.server.db_path,
                        {"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]},
                        header,
                        self.server.capture,
                    )
                return self.send_json(
                    200, {"jsonrpc": "2.0", "id": body.get("id"), **rpc}
                )
            self.send_json(404, {})
        except Denied as exc:
            self.send_json(403, {"error": exc.code})
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RecursionError,
            OverflowError,
        ):
            self.send_json(400, {"error": "invalid request"})
        except TimeoutError:
            self.send_json(408, {})
        except UpstreamUnavailable:
            self.send_json(503, {"error": "decision service unavailable"})
        except storage.Conflict:
            self.send_json(409, {})
        except sqlite3.Error:
            self.send_json(503, {})
        except Exception:
            self.send_json(502, {"error": "adapter failure"})


def server(
    path, port, approved=(), *, capture=False, operator_key=None, host="127.0.0.1"
):
    storage.initialize(path)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.systemone_url = os.getenv("TRACEFORGE_SYSTEMONE_URL", "")
    httpd.origins = {"http://127.0.0.1:3868"} | {
        v.strip()
        for v in os.getenv("TRACEFORGE_CORS_ORIGINS", "").split(",")
        if v.strip() and v.strip() != "*"
    }
    httpd.db_path = path
    httpd.recorder = Recorder(path)
    httpd.capture = capture
    httpd.operator_key = operator_key or os.getenv("TRACEFORGE_OPERATOR_TOKEN")
    httpd.proxy = Proxy(path, systemone_url=httpd.systemone_url)
    return httpd


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--db", default="traceforge.sqlite3")
    parser.add_argument("--label", action="append", help=argparse.SUPPRESS)
    parser.add_argument("--capture-payload", action="store_true")
    parser.add_argument(
        "--tools-config",
        help="Trusted JSON list of {url,name,readonly} upstream bindings",
    )
    args = parser.parse_args()
    with server(
        args.db, args.port, capture=args.capture_payload, host=args.host
    ) as httpd:
        if args.tools_config:
            with open(args.tools_config, encoding="utf-8") as file:
                for binding in json.load(file):
                    adapter = HttpTool(
                        binding["url"], binding["name"], readonly=binding["readonly"]
                    )
                    httpd.proxy.register(
                        adapter.describe, adapter.execute, readonly=binding["readonly"]
                    )
        httpd.serve_forever()


if __name__ == "__main__":
    main()
