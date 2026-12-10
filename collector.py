"""Local OTLP/HTTP JSON collector. Run python collector.py --help."""
import argparse
import json
import os
import re
import socket
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LIMIT = 256 * 1024
LABELS = {
    "gen_ai.operation.name": {"chat", "generate_content", "embeddings", "execute_tool", "invoke_agent"},
    "gen_ai.route.tier": {"small", "strong"},
}
COUNTERS = {"gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"}
CONFIGURED = {"gen_ai.provider.name", "gen_ai.request.model", "gen_ai.response.model", "gen_ai.tool.name"}


def rows(obj, key):
    value = obj.get(key, [])
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(key)
    return value


def identifier(obj, key, width):
    value = obj[key]
    if not isinstance(value, str) or not re.fullmatch(f"[0-9a-fA-F]{{{width}}}", value) or not int(value, 16):
        raise ValueError(key)
    return value.lower()


def attributes(span, approved):
    result = {}
    for item in rows(span, "attributes"):
        key = item["key"]
        if key in COUNTERS:
            raw = item["value"]["intValue"]
            if type(raw) not in (int, str) or not re.fullmatch(r"[0-9]{1,19}", str(raw)) or int(raw) >= 2**63:
                raise ValueError(key)
            result[key] = int(raw)
        elif key == "gen_ai.cache.hit":
            raw = item["value"]["boolValue"]
            if type(raw) is not bool:
                raise ValueError(key)
            result[key] = raw
        elif key in LABELS or key in CONFIGURED:
            label = item["value"]["stringValue"]
            if label in LABELS.get(key, approved):
                result[key] = label
    return json.dumps(result, sort_keys=True, separators=(",", ":"))


def initialize(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS otel_traces(trace_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS otel_spans(
                trace_id TEXT REFERENCES otel_traces(trace_id), span_id TEXT,
                parent_id TEXT, attributes TEXT NOT NULL,
                PRIMARY KEY(trace_id, span_id));
        """)


class Conflict(Exception):
    pass


def ingest(path, payload, approved):
    if not isinstance(payload, dict) or "resourceSpans" not in payload:
        raise ValueError("resourceSpans")
    with closing(sqlite3.connect(path, timeout=5)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        for resource in rows(payload, "resourceSpans"):
            for scope in rows(resource, "scopeSpans"):
                for span in rows(scope, "spans"):
                    trace = identifier(span, "traceId", 32)
                    sid = identifier(span, "spanId", 16)
                    parent = identifier(span, "parentSpanId", 16) if span.get("parentSpanId") != "" and "parentSpanId" in span else None
                    attrs = attributes(span, approved)
                    db.execute("INSERT INTO otel_traces VALUES (?) ON CONFLICT DO NOTHING", (trace,))
                    written = db.execute("INSERT INTO otel_spans VALUES (?,?,?,?) ON CONFLICT DO NOTHING",
                                         (trace, sid, parent, attrs))
                    if not written.rowcount:
                        old = db.execute("SELECT parent_id,attributes FROM otel_spans WHERE trace_id=? AND span_id=?",
                                         (trace, sid)).fetchone()
                        if old != (parent, attrs):
                            raise Conflict()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Request paths and payloads must never enter access logs.

    def do_POST(self):
        status = 200
        try:
            if self.path != "/v1/traces":
                status = 404
            elif self.headers.get_content_type() != "application/json" or self.headers.get("Content-Encoding", "identity") != "identity":
                status = 415
            elif self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                status = 400
            else:
                length = int(self.headers["Content-Length"])
                if length < 0:
                    raise ValueError()
                if length > LIMIT:
                    status = 413
                else:
                    self.connection.settimeout(3)
                    body = self.rfile.read(length)
                    if len(body) != length:
                        raise ValueError()
                    ingest(self.server.db_path, json.loads(body), self.server.approved)
        except (ValueError, KeyError, TypeError, RecursionError):
            status = 400
        except TimeoutError:
            status = 408
        except Conflict:
            status = 409
        except sqlite3.OperationalError:
            status = 503
        body = b"{}" if status == 200 else b'{"error":"request failed"}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if status == 413:
            # Windows may reset a socket with unread upload bytes and discard the response.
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


def server(path, port, approved=()):
    initialize(path)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.db_path = path
    httpd.approved = frozenset(approved)
    return httpd


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="traceforge.sqlite3")
    parser.add_argument("--port", type=int, default=os.getenv("TRACEFORGE_PORT", "8868"))
    parser.add_argument("--label", action="append", default=[], help="Approved public provider/model/tool label (repeatable)")
    args = parser.parse_args()
    with server(args.db, args.port, args.label) as httpd:
        httpd.serve_forever()
