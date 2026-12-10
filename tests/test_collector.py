import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from collector import LIMIT, server


class CollectorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "test.sqlite3"
        self.http = server(self.db, 0, ["demo-model"])
        self.addCleanup(self.http.server_close)
        thread = threading.Thread(
            target=self.http.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.http.shutdown)

    def call(self, data):
        with closing(HTTPConnection(*self.http.server_address, timeout=5)) as client:
            client.request(
                "POST", "/v1/traces", data, {"Content-Type": "application/json"}
            )
            response = client.getresponse()
            response.read()
            return response.status

    def batch(self, *spans):
        return json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": spans}]}]})

    def span(self, n=1, **kw):
        return dict(traceId="f" * 32, spanId=f"{n:016x}", **kw)

    def query(self, sql):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute(sql).fetchall()

    def test_concurrent_retries(self):
        body = self.batch(self.span())
        with ThreadPoolExecutor(6) as pool:
            self.assertEqual(list(pool.map(self.call, [body] * 12)), [200] * 12)
        self.assertEqual(self.query("SELECT count(*) FROM otel_spans"), [(1,)])

    def test_conflict_rolls_back_new_span(self):
        self.assertEqual(self.call(self.batch(self.span())), 200)
        batch = self.batch(self.span(2), self.span(parentSpanId="2" * 16))
        self.assertEqual(self.call(batch), 409)
        self.assertEqual(self.query("SELECT count(*) FROM otel_spans"), [(1,)])

    def test_invalid_tail_rolls_back_trace(self):
        bad = self.span(2)
        bad["traceId"] = "0" * 32
        self.assertEqual(self.call(self.batch(self.span(), bad)), 400)
        for table in ("otel_traces", "otel_spans"):
            self.assertEqual(self.query(f"SELECT count(*) FROM {table}"), [(0,)])

    def test_privacy_and_typed_fields(self):
        marker = "fixture@example.invalid"
        attrs = [
            {"key": "gen_ai.request.model", "value": {"stringValue": "demo-model"}},
            {"key": "gen_ai.response.model", "value": {"stringValue": marker}},
            {"key": "gen_ai.usage.input_tokens", "value": {"intValue": "23"}},
            {"key": "gen_ai.cache.hit", "value": {"boolValue": False}},
            {"key": "prompt", "value": {"stringValue": marker}},
        ]
        self.assertEqual(
            self.call(self.batch(self.span(name=marker, attributes=attrs))), 200
        )
        (stored,) = self.query("SELECT attributes_json FROM otel_spans")[0]
        self.assertEqual(
            json.loads(stored),
            {
                "gen_ai.request.model": "demo-model",
                "gen_ai.usage.input_tokens": 23,
                "gen_ai.cache.hit": False,
            },
        )
        for file in self.db.parent.glob("test.sqlite3*"):
            self.assertNotIn(marker.encode(), file.read_bytes())

    def test_invalid_type_and_oversize(self):
        attr = {"key": "gen_ai.usage.input_tokens", "value": {"intValue": True}}
        self.assertEqual(self.call(self.batch(self.span(attributes=[attr]))), 400)
        self.assertEqual(self.call(b" " * (LIMIT + 1)), 413)


if __name__ == "__main__":
    unittest.main(verbosity=2)
