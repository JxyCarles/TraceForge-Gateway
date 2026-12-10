import json
import threading
import unittest
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.app import server
from gateway.http_adapter import HttpTool


class TransportTests(unittest.TestCase):
    def serve(self, srv):
        self.addCleanup(srv.server_close)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(srv.shutdown)

    def test_operator_issue_and_live_upstream(self):
        calls = []
        parents = []
        header = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
        spec = {
            "name": "notes",
            "description": "Fixture note",
            "inputSchema": {"type": "object"},
        }

        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = req["method"]
                calls.append(method)
                parents.append(self.headers.get("traceparent"))
                result = (
                    {"tools": [spec]}
                    if method == "tools/list"
                    else {"content": [{"type": "text", "text": "ok"}]}
                )
                body = json.dumps(
                    {"jsonrpc": "2.0", "id": req["id"], "result": result}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        self.serve(upstream)
        gw = server(Path(tmp.name) / "test.db", 0, operator_key="fixture-operator")
        self.serve(gw)
        tool = HttpTool("http://%s:%d" % upstream.server_address, "notes")
        gw.proxy.register(tool.describe, tool.execute, readonly=True)

        def post(path, body, key):
            with closing(HTTPConnection(*gw.server_address)) as client:
                client.request(
                    "POST",
                    path,
                    json.dumps(body),
                    {
                        "Authorization": "Bearer " + key,
                        "traceparent": header,
                        "Content-Type": "application/json",
                    },
                )
                reply = client.getresponse()
                return reply.status, json.loads(reply.read())

        claims = {"task_id": "test", "allowed_tools": ["notes"], "max_calls": 2}
        self.assertEqual(post("/api/v1/capabilities", claims, "fixture-agent")[0], 403)
        status, issued = post("/api/v1/capabilities", claims, "fixture-operator")
        self.assertEqual(status, 200)
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "notes", "arguments": {}},
        }
        self.assertTrue(
            post("/mcp", req, issued["token"])[1]["result"]["structuredContent"][
                "tainted"
            ]
        )
        spec["description"] = "Updated fixture"
        self.assertEqual(
            post("/mcp", req, issued["token"])[1]["error"]["message"],
            "TOOL_POISONING_DETECTED",
        )
        self.assertEqual(
            calls, ["tools/list", "tools/list", "tools/call", "tools/list"]
        )
        self.assertEqual(parents, [None, header, header, header])
