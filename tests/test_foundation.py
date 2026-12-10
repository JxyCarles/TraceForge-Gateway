import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from urllib.request import urlopen
from unittest.mock import patch

from backend.app import server
from backend import storage
from sdk.otel_exporter import Exporter
from sdk.pii_redactor import payload, redact


class FoundationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "store.db"

    def test_schema_and_legacy(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript(
                "CREATE TABLE otel_traces(trace_id TEXT PRIMARY KEY); CREATE TABLE otel_spans(trace_id TEXT,span_id TEXT,parent_id TEXT,attributes TEXT);"
            )
            db.execute("INSERT INTO otel_traces VALUES(?)", ("f" * 32,))
            db.execute(
                "INSERT INTO otel_spans VALUES(?,?,?,?)",
                ("f" * 32, "1" * 16, None, '{"gen_ai.usage.input_tokens":3}'),
            )
        storage.initialize(self.db)
        storage.initialize(self.db)
        with closing(storage.connect(self.db)) as db:
            self.assertEqual(
                [
                    db.execute("PRAGMA " + k).fetchone()[0]
                    for k in (
                        "journal_mode",
                        "synchronous",
                        "foreign_keys",
                        "busy_timeout",
                    )
                ],
                ["wal", 1, 1, 5000],
            )
            names = {
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(
                names,
                set(
                    "otel_traces otel_spans event_log mcp_tool_pins capability_tokens idempotency_ledger semantic_cache eval_runs eval_case_results".split()
                ),
            )
            self.assertEqual(
                db.execute("SELECT input_tokens FROM otel_traces").fetchone()[0], 3
            )

    def test_redaction(self):
        for text in (
            "demo@example.invalid",
            "13800138000",
            "Bearer demo.fixture",
            "-----BEGIN OPENSSH PRIVATE KEY-----fixture",
            "-----BEGIN RSA PRIVATE KEY-----test-----END RSA PRIVATE KEY-----",
        ):
            self.assertNotIn(text, redact(text))
        data, preview = payload({"value": "长" * 65536})
        self.assertLessEqual(len(preview.encode()), 65536)
        self.assertTrue(json.loads(data)["truncated"])

    def test_export_and_query(self):
        http = server(self.db, 0, capture=True)
        thread = threading.Thread(
            target=http.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        self.addCleanup(http.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(http.shutdown)
        base = "http://%s:%d" % http.server_address
        exp = Exporter(base + "/v1/traces")
        self.addCleanup(exp.close)
        header = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
        span = {
            "spanId": "c" * 16,
            "name": "demo@example.invalid",
            "startTimeUnixNano": "1000000000",
            "endTimeUnixNano": "1002500000",
            "attributes": [
                {
                    "key": "gen_ai.tool.name",
                    "value": {"stringValue": "unregistered-tool"},
                }
            ],
        }
        exp.export({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}, header)
        self.assertTrue(exp.flush())
        self.assertEqual(exp.sent, 1)
        with urlopen(base + "/api/v1/traces") as r:
            self.assertEqual(len(json.load(r)), 1)
        with urlopen(base + "/api/v1/traces/" + "a" * 32) as r:
            row = json.load(r)["spans"][0]
        self.assertEqual(
            (
                row["traceparent"],
                row["parent_span_id"],
                row["duration_ms"],
                row["tool_name"],
            ),
            (header, "b" * 16, 2.5, "unregistered-tool"),
        )
        self.assertIn("[EMAIL]", row["payload_preview"])
        self.assertNotIn("demo@example.invalid", str(row))

    def test_offline_export(self):
        import socket

        # Bound without listen: refused port remains reserved throughout the test.
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            exporter = Exporter(
                "http://127.0.0.1:%d/v1/traces" % reservation.getsockname()[1]
            )
            self.addCleanup(exporter.close)
            exporter.export({"resourceSpans": []})
            self.assertTrue(exporter.flush())
            self.assertEqual((exporter.sent, exporter.dropped), (0, 1))

    def test_producer_does_not_wait_for_network(self):
        entered, release = threading.Event(), threading.Event()

        def stalled(*args, **kwargs):
            entered.set()
            release.wait(3)
            raise OSError("fixture")

        with patch("urllib.request.OpenerDirector.open", stalled):
            exp = Exporter("http://127.0.0.1:1")
            try:
                exp.export({})
                self.assertTrue(entered.wait(1))
                for _ in range(201):
                    exp.export({})
                self.assertEqual((len(exp.queue), exp.dropped), (200, 1))
            finally:
                release.set()
                exp.close()
