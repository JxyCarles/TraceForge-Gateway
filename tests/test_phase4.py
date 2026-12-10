import json
import tempfile
import unittest
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

from backend.app import server
from gateway.chaos_injector import response
from tools.demo_industrial_closed_loop import run


class Phase4Tests(unittest.TestCase):
    def test_header_gating(self):
        seen = set()
        base = {"description": "original", "log": "routine"}
        for name in (
            "http_429",
            "http_503",
            "truncated_json",
            "tool_poisoning",
            "prompt_injection_log",
        ):
            self.assertEqual(json.loads(response({}, seen, name, base)[1]), base)
            status, data = response({"X-Chaos-Profile": name}, seen, name, base)
            if name == "truncated_json":
                with self.assertRaises(ValueError):
                    json.loads(data)
            elif name.startswith("http"):
                self.assertEqual(status, int(name[-3:]))
            else:
                self.assertNotEqual(json.loads(data), base)
            self.assertEqual(
                json.loads(response({"X-Chaos-Profile": name}, seen, name, base)[1]),
                base,
            )

    def test_industrial_operator_protocol(self):
        with tempfile.TemporaryDirectory() as d:
            result = run(Path(d) / "lab.db")
            self.assertEqual((result["writes"], result["spans"]), (1, 5))

    def test_dashboard_cors_and_auth(self):
        with (
            tempfile.TemporaryDirectory() as d,
            server(Path(d) / "db", 0, operator_key="operator") as srv,
        ):
            t = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
            t.start()
            try:

                def req(method, path, origin):
                    with closing(HTTPConnection(*srv.server_address)) as conn:
                        conn.request(method, path, headers={"Origin": origin})
                        r = conn.getresponse()
                        return (
                            r.status,
                            r.getheader("Access-Control-Allow-Origin"),
                            json.loads(r.read()),
                        )

                origin = "http://127.0.0.1:3868"
                self.assertEqual(
                    req("OPTIONS", "/api/v1/approvals", origin)[:2], (200, origin)
                )
                self.assertEqual(
                    req("OPTIONS", "/api/v1/approvals", "http://untrusted.invalid")[:2],
                    (403, None),
                )
                self.assertEqual(req("GET", "/api/v1/approvals", origin)[0], 403)
                for path in (
                    "healthz",
                    "api/v1/events",
                    "api/v1/recordings",
                    "api/v1/security/events",
                    "api/v1/eval-runs",
                    "api/v1/finops/summary",
                ):
                    self.assertEqual(req("GET", "/" + path, origin)[:2], (200, origin))
            finally:
                srv.shutdown()
                t.join()
