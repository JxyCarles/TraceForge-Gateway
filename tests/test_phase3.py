import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from backend import storage
from backend.app import server
from gateway.finops_router import Router
from gateway.mcp_proxy import Proxy, digest
from replay.compressors import compress, count_tokens
from replay.deterministic_proxy import Recorder
from replay.event_store import EventStore
from sdk.pii_redactor import canonical


class Phase3(unittest.TestCase):
    evidence = {}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "trace.db"
        storage.initialize(self.db)

    def test_slow_discovery_allows_other_writer(self):
        entered, release = threading.Event(), threading.Event()
        proxy = Proxy(self.db)

        def describe():
            if ready:
                entered.set()
                if not release.wait(4):
                    raise TimeoutError("test did not release discovery")
            return {"name": "read", "description": "fixture", "inputSchema": {}}

        ready = False
        proxy.register(describe, lambda args: 1, readonly=True)
        token = proxy.issue("a", ["read"])
        ready = True
        with ThreadPoolExecutor(2) as pool:
            call = pool.submit(proxy.call, token, "read", {})
            try:
                self.assertTrue(entered.wait(2))
                writer = pool.submit(proxy.issue, "other", ["read"])
                self.assertTrue(writer.result(timeout=2))
                self.assertFalse(call.done())
            finally:
                release.set()
            self.assertEqual(call.result()["result"], 1)

    def test_schema_parity_immutable(self):
        ddl = Path(storage.__file__).with_name("schema.sql").read_text("utf-8-sig")
        with (
            closing(sqlite3.connect(":memory:")) as fresh,
            closing(storage.connect(self.db)) as runtime,
        ):
            fresh.executescript(ddl)
            sql = "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
            self.assertEqual(
                fresh.execute(sql).fetchall(), [tuple(r) for r in runtime.execute(sql)]
            )
        events = EventStore(self.db)
        events.complete("run", 1, "hash", {"result": "ready"})
        with self.assertRaises(storage.Conflict):
            events.complete("run", 1, "hash", {})
        with closing(storage.connect(self.db)) as db:
            for statement in ("DELETE FROM event_log", "UPDATE event_log SET seq_no=3"):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(statement)

    def test_record_and_fork_http(self):
        srv = server(self.db, 0, operator_key="fixture", capture=True)
        self.addCleanup(srv.server_close)
        thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.01}
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(srv.shutdown)
        counts = {"read": 0, "write": 0}

        def bind(n):
            def execute(args):
                counts[n] += 1
                return {"call": counts[n], "value": args["v"]}

            srv.proxy.register(
                lambda: {"name": n, "description": "fixture", "inputSchema": {}},
                execute,
                readonly=n == "read",
            )

        for n in counts:
            bind(n)
        token = srv.proxy.issue("original", ["read"], max_calls=3)
        trace = "e" * 32

        def post(path, body, headers):
            with closing(HTTPConnection(*srv.server_address, timeout=3)) as client:
                client.request(
                    "POST",
                    path,
                    json.dumps(body),
                    {"Content-Type": "application/json", **headers},
                )
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                return json.loads(response.read())

        original = []
        for value in (3, 3, 4):
            reply = post(
                "/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "read", "arguments": {"v": value}},
                },
                {
                    "Authorization": "Bearer " + token,
                    "traceparent": "00-" + trace + "-" + "1" * 16 + "-01",
                },
            )
            original.append(reply["result"]["structuredContent"])
        fork_token = srv.proxy.issue("fork", ["read", "write"], max_calls=2)

        def fork(changes):
            return post(
                "/api/v1/traces/" + trace + "/fork-replay",
                {"start_step": 2, "changes": changes},
                {
                    "Authorization": "Bearer fixture",
                    "X-TraceForge-Capability": fork_token,
                },
            )["steps"]

        exact = fork({})
        equal = sum(
            canonical(a) == canonical(b["result"])
            for a, b in zip(original, exact, strict=True)
        )
        self.assertEqual(equal, len(original))
        self.assertEqual(counts["read"], 3)
        edited = fork(
            {
                "2": {"name": "read", "arguments": {"v": 8}},
                "3": {"name": "write", "arguments": {"v": 7}},
            }
        )
        branches = [r["branch"] for r in edited]
        self.assertEqual(branches, ["exact_hit", "drift_readonly", "drift_blocked"])
        self.assertEqual(counts, {"read": 4, "write": 0})
        self.evidence["replay"] = {
            "equal": equal,
            "recorded": len(original),
            "fidelity": equal / len(original),
            "branches": branches,
            "executions": counts,
        }

    def test_llm_record_key_and_namespace(self):
        recorder = Recorder(self.db)
        request = {"model": "local", "messages": ["fixture"]}
        recorder.capture(
            "a" * 32, "llm", request, lambda req: {"answer": req["messages"][0]}
        )
        self.assertEqual(
            recorder.fork("a" * 32, 1, {"1": dict(reversed(list(request.items())))})[0][
                "branch"
            ],
            "exact_hit",
        )
        self.assertEqual(
            recorder.fork("a" * 32, 1, {"1": {**request, "model": "different"}})[0][
                "branch"
            ],
            "drift_blocked",
        )
        with self.assertRaises(LookupError):
            recorder.fork("b" * 32, 1, {})

    def test_compression(self):
        msgs = [
            {
                "role": "user",
                "content": "Determine when the link first failed and whether it recovered.",
            }
        ]
        for i, state in enumerate(["online"] * 6 + ["timeout"] * 4 + ["online"] * 5):
            msgs.append(
                {
                    "role": "tool",
                    "name": "poll_link",
                    "timestamp": f"09:00:{i:02d}",
                    "node": "relay-03",
                    "status": state,
                    "register": "link_health",
                    "protocol": "modbus",
                    "quality": "sampled",
                }
            )
        msgs.append(
            {
                "role": "user",
                "content": "Report all transitions with their first and last observation times.",
            }
        )
        methods = ("full", "sliding_window", "rule_summary")
        counts = {mode: count_tokens(compress(msgs, mode)) for mode in methods}
        summary = compress(msgs, "rule_summary")
        self.assertEqual([s["count"] for s in summary[1:-1]], [6, 4, 5])
        self.assertEqual(
            [(s["first"], s["last"]) for s in summary[1:-1]],
            [
                (msgs[a]["timestamp"], msgs[b]["timestamp"])
                for a, b in [(1, 6), (7, 10), (11, 15)]
            ],
        )
        self.assertEqual(summary[0], msgs[0])
        self.assertEqual(summary[-1], msgs[-1])
        saving = 1 - counts["rule_summary"] / counts["full"]
        self.assertGreaterEqual(saving, 0.30)
        self.evidence["compression"] = {
            "encoding": "ByT5 UTF-8 byte tokens, content only",
            "corpus_sha256": digest(msgs),
            "tokens": counts,
            "saving_fraction": saving,
            "run_lengths": [s["count"] for s in summary[1:-1]],
        }

    def test_finops(self):
        calls = []

        def small(prompt):
            calls.append("small")
            if prompt == "invalid":
                return "{"
            return {
                "answer": str(len(calls)),
                "confidence": 0.2 if prompt == "low" else 0.99,
                "usage_tokens": 12,
            }

        def strong(prompt):
            calls.append("strong")
            return json.dumps(
                {"answer": "review", "confidence": 0.9, "usage_tokens": 20}
            )

        router = Router(self.db, "fixture-policy-v1", small, strong)
        prompt = "Static reference manual for commissioning a protection relay and checking its diagnostic register configuration"
        miss = router.route(prompt, cacheable=True)
        hit = router.route(prompt + ".", cacheable=True)
        self.assertFalse(miss["gen_ai.cache.hit"])
        self.assertTrue(hit["gen_ai.cache.hit"])
        self.assertEqual(hit["saved_tokens_unit"], 12)
        live = [router.route(prompt, cacheable=False) for _ in range(2)]
        self.assertTrue(all(not x["gen_ai.cache.hit"] for x in live))
        self.assertNotEqual(live[0]["result"], live[1]["result"])
        routes = {}
        for text, risk in [("invalid", False), ("low", False), (prompt, True)]:
            before = len(calls)
            x = router.route(text, cacheable=True, high_risk=risk)
            self.assertEqual(x["gen_ai.route.tier"], "strong")
            self.assertEqual(
                calls[before:], ["strong"] if risk else ["small", "strong"]
            )
            routes["high_risk" if risk else text] = calls[before:]
        with closing(storage.connect(self.db)) as db:
            row = db.execute(
                "SELECT cache_hit,route_tier FROM otel_spans WHERE trace_id=?",
                (hit["trace_id"],),
            ).fetchone()
            self.assertEqual(tuple(row), (1, "small"))
        self.evidence["finops"] = {
            "static_hit": hit["gen_ai.cache.hit"],
            "dynamic_hits": [x["gen_ai.cache.hit"] for x in live],
            "saved_tokens_unit": hit["saved_tokens_unit"],
            "adapter_calls": calls,
            "escalation": routes,
        }
