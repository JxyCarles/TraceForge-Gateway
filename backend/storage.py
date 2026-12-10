import hashlib
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sdk.pii_redactor import canonical, payload, redact

MAPPING = dict(
    zip(
        (
            "gen_ai." + k
            for k in (
                "operation.name",
                "provider.name",
                "request.model",
                "response.model",
                "tool.name",
                "usage.input_tokens",
                "usage.output_tokens",
                "cache.hit",
                "route.tier",
            )
        ),
        (
            "operation_name",
            "provider_name",
            "request_model",
            "response_model",
            "tool_name",
            "input_tokens",
            "output_tokens",
            "cache_hit",
            "route_tier",
        ),
    )
)
MAPPING["tainted"] = "tainted"


class Conflict(Exception):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA busy_timeout=5000")
    return db


@contextmanager
def write(path):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def initialize(path):
    ddl = Path(__file__).with_name("schema.sql").read_text("utf-8-sig")
    with closing(connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        old = any(
            r["name"] == "attributes"
            for r in db.execute("PRAGMA table_info(otel_spans)")
        )
        if old:
            db.execute("ALTER TABLE otel_spans RENAME TO old_spans")
            db.execute("ALTER TABLE otel_traces RENAME TO old_traces")
        statement = ""
        for line in ddl.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                db.execute(statement)
                statement = ""
        if "evidence_json" not in {r["name"] for r in db.execute("PRAGMA table_info(eval_case_results)")}:
            db.execute("""ALTER TABLE eval_case_results ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '{}'""")
        for col, typ in {
            "name": "TEXT",
            "operation_name": "TEXT",
            "provider_name": "TEXT",
            "request_model": "TEXT",
            "response_model": "TEXT",
            "tool_name": "TEXT",
            "cache_hit": "INTEGER",
            "route_tier": "TEXT",
            "tainted": "INTEGER",
            "duration_ms": "REAL",
            "started_at": "TEXT",
            "attributes_json": "TEXT",
            "payload_preview": "TEXT",
            "payload_json": "TEXT",
        }.items():
            if col not in {
                r["name"] for r in db.execute("PRAGMA table_info(otel_traces)")
            }:
                db.execute(f"ALTER TABLE otel_traces ADD COLUMN {col} {typ}")
        if old:
            for row in db.execute("SELECT * FROM old_spans"):
                attrs = json.loads(row["attributes"])
                entries = [
                    {
                        "key": k,
                        "value": {
                            (
                                "boolValue"
                                if type(v) is bool
                                else "intValue"
                                if type(v) is int
                                else "stringValue"
                            ): v
                        },
                    }
                    for k, v in attrs.items()
                ]
                item = {
                    "traceId": row["trace_id"],
                    "spanId": row["span_id"],
                    "attributes": entries,
                }
                if row["parent_id"]:
                    item["parentSpanId"] = row["parent_id"]
                save(db, item, "", "", False)
            for row in db.execute("SELECT trace_id FROM otel_traces"):
                aggregate(db, row[0])
            db.execute("DROP TABLE old_spans")
            db.execute("DROP TABLE old_traces")


def ident(value, size):
    if (
        not isinstance(value, str)
        or not re.fullmatch(f"[a-fA-F0-9]{{{size}}}", value)
        or int(value, 16) == 0
    ):
        raise ValueError("identifier")
    return value.lower()


def context(header):
    if header:
        m = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})", header)
        if not m:
            raise ValueError("traceparent")
        return ident(m[1], 32), ident(m[2], 16)
    return None, None


def rows(obj, name):
    value = obj.get(name, [])
    if not isinstance(value, list) or any(not isinstance(i, dict) for i in value):
        raise ValueError(name)
    return value


def integer(value):
    if (
        type(value) not in (int, str)
        or not re.fullmatch(r"\d{1,19}", str(value), re.ASCII)
        or int(value) >= 2**63
    ):
        raise ValueError("integer")
    return int(value)


def metrics(span):
    attrs = {}
    for item in rows(span, "attributes"):
        k = item["key"]
        col = MAPPING.get(k)
        if not col:
            continue
        if k in attrs:
            raise ValueError("duplicate attribute")
        value = item["value"]
        if col in ("input_tokens", "output_tokens"):
            v = integer(value["intValue"])
        elif col in ("cache_hit", "tainted"):
            v = value["boolValue"]
            if type(v) is not bool:
                raise ValueError(k)
        else:
            v = value["stringValue"]
            if not isinstance(v, str):
                raise ValueError(k)
            if redact(v) != v:
                continue
        attrs[k] = v
    return attrs


def save(db, span, header, app, capture):
    ht, hp = context(header)
    trace = ident(span.get("traceId", ht), 32)
    sid = ident(span["spanId"], 16)
    if ht and ht != trace:
        raise ValueError("trace context mismatch")
    parent = span.get("parentSpanId") or (hp if hp != sid else None)
    if parent:
        parent = ident(parent, 16)
    attrs = metrics(span)
    cols = {MAPPING[k]: v for k, v in attrs.items()}
    op = cols.get("operation_name", "")
    name = redact(
        span.get(
            "name",
            (op + " " + cols.get("request_model", cols.get("tool_name", ""))).strip(),
        )
    )
    start = integer(span["startTimeUnixNano"]) if "startTimeUnixNano" in span else None
    end = integer(span["endTimeUnixNano"]) if "endTimeUnixNano" in span else start
    if end is not None and (start is None or end < start):
        raise ValueError("timeline")
    status = span.get("status", {}).get("code", 0)
    if type(status) not in (int, str) or status not in (
        0,
        1,
        2,
        "STATUS_CODE_UNSET",
        "STATUS_CODE_OK",
        "STATUS_CODE_ERROR",
    ):
        raise ValueError("status")
    body, preview = payload(span) if capture else ("{}", "")
    record = dict(
        trace_id=trace,
        span_id=sid,
        parent_span_id=parent,
        name=name,
        operation_name=op,
        status="error" if status in (2, "STATUS_CODE_ERROR") else "ok",
        attributes_json=canonical(attrs),
        payload_json=body,
        payload_preview=preview,
        traceparent=header,
        duration_ms=(end - start) / 1e6 if start is not None else 0,
    )
    record.update(cols)
    digest = hashlib.sha256(canonical([record, start, end, app]).encode()).hexdigest()
    prev = db.execute(
        "SELECT record_hash FROM otel_spans WHERE trace_id=? AND span_id=?",
        (trace, sid),
    ).fetchone()
    if prev:
        if prev[0] != digest:
            raise Conflict()
        return
    stamp = (
        datetime.fromtimestamp(start // 10**9, timezone.utc)
        .replace(microsecond=(start % 10**9) // 1000)
        .isoformat(timespec="microseconds")
        if start is not None
        else now()
    )
    db.execute(
        "INSERT INTO otel_traces(trace_id,app_name,status,created_at) VALUES(?,?,'ok',?) ON CONFLICT DO NOTHING",
        (trace, app, stamp),
    )
    record.update(
        started_at=stamp,
        record_hash=digest,
        step_index=db.execute(
            "SELECT coalesce(max(step_index),-1)+1 FROM otel_spans WHERE trace_id=?",
            (trace,),
        ).fetchone()[0],
    )
    db.execute(
        f"INSERT INTO otel_spans({','.join(record)}) VALUES({','.join('?' for _ in record)})",
        tuple(record.values()),
    )
    return trace


def aggregate(db, trace):
    # Refresh summaries once per affected trace after validating the entire batch.
    first = db.execute(
        "SELECT * FROM otel_spans WHERE trace_id=? ORDER BY started_at,span_id LIMIT 1",
        (trace,),
    ).fetchone()
    descriptive = (
        "name",
        "operation_name",
        "provider_name",
        "request_model",
        "response_model",
        "tool_name",
        "route_tier",
        "started_at",
        "attributes_json",
        "payload_json",
        "payload_preview",
    )
    totals = db.execute(
        """SELECT sum(input_tokens),sum(output_tokens),max(tainted),max(cache_hit),
                        CASE WHEN max(status='error') THEN 'error' ELSE 'ok' END
                        FROM otel_spans WHERE trace_id=?""",
        (trace,),
    ).fetchone()
    db.execute(
        "UPDATE otel_traces SET "
        + ",".join(k + "=?" for k in descriptive)
        + ",input_tokens=?,output_tokens=?,tainted=?,cache_hit=?,status=? WHERE trace_id=?",
        (*(first[k] for k in descriptive), *totals, trace),
    )
    spans = db.execute(
        "SELECT started_at,duration_ms FROM otel_spans WHERE trace_id=?", (trace,)
    ).fetchall()
    origin = datetime.fromisoformat(first["started_at"])
    elapsed = max(
        (datetime.fromisoformat(r[0]) - origin).total_seconds() * 1000 + r[1]
        for r in spans
    )
    db.execute(
        "UPDATE otel_traces SET total_ms=?,duration_ms=? WHERE trace_id=?",
        (round(elapsed), elapsed, trace),
    )


def ingest(path, document, header="", capture=False):
    if not isinstance(document, dict) or "resourceSpans" not in document:
        raise ValueError("resourceSpans")
    context(header)
    with write(path) as db:
        affected = set()
        for resource in rows(document, "resourceSpans"):
            app = ""
            for attr in rows(resource.get("resource", {}), "attributes"):
                if attr["key"] == "service.name":
                    app = redact(attr["value"]["stringValue"])
            for scope in rows(resource, "scopeSpans"):
                for span in rows(scope, "spans"):
                    trace = save(db, span, header, app, capture)
                    if trace:
                        affected.add(trace)
        for trace in affected:
            aggregate(db, trace)


def query(path, trace=None):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN")
        if trace is None:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT trace_id,app_name,started_at,status,tainted,duration_ms,input_tokens,output_tokens FROM otel_traces ORDER BY started_at DESC LIMIT 100"
                )
            ]
        row = db.execute(
            "SELECT * FROM otel_traces WHERE trace_id=?", (ident(trace, 32),)
        ).fetchone()
        if row:
            return {
                **dict(row),
                "spans": [
                    dict(r)
                    for r in db.execute(
                        "SELECT * FROM otel_spans WHERE trace_id=? ORDER BY started_at,step_index",
                        (trace.lower(),),
                    )
                ],
            }
