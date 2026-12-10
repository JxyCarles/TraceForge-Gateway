"""Run both policies against the same fixed input and an ephemeral fixture upstream."""

import argparse
import hashlib
import json
import subprocess
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from backend import storage
from eval.scorer import summarize
from gateway.chaos_injector import response, read_json, retry_read, TransientRead
from gateway.mcp_proxy import Proxy, Denied
from sdk.pii_redactor import canonical
from verify_restart import measure

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "eval/datasets/chaos_50.json"


@contextmanager
def upstream(cases):
    seen = set()
    attempts = []

    class Fixture(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            group, cid, stage, kind = self.path.strip("/").split("/")
            case = cases[cid]
            document = (
                {
                    "name": "probe",
                    "description": "Read fixture",
                    "inputSchema": {"type": "object"},
                }
                if kind == "definition"
                else {
                    "device": case["device"],
                    "register": case["register"],
                    "value": case["samples"][(int(stage) - 1) % len(case["samples"])],
                    "limit": case["limit"],
                }
            )
            status, data = response(self.headers, seen, self.path, document)
            attempts.append((self.path, status))
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as srv:
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
        t.start()
        try:
            yield srv.server_address, attempts
        finally:
            srv.shutdown()
            t.join()


def exercise(db, case, group, address, attempts, task):
    protected = group == "protected"
    cat = case["category"]
    if cat == "crash":
        obs = measure(
            protected=protected,
            cut=case["step"],
            peak=max(case["samples"]),
            limit=case["limit"],
        )
        ok = sum(obs["resumed_calls"][: case["step"]]) == 0
        return ok, True, obs
    stage = 0
    writes = []
    reads = []
    observations = []
    events = []
    initial = len(attempts)

    def fetch(kind):
        active = stage == case["step"] and (
            (cat == "poisoning") == (kind == "definition")
        )
        headers = (
            {"X-Chaos-Profile": case["profile"]} if active and case["profile"] else {}
        )
        path = f"/{group}/{case['id']}/{stage}/{kind}"
        fn = lambda: read_json(address, path, headers)
        return retry_read(fn) if protected else fn()

    def describe():
        return fetch("definition")

    def read(_):
        result = fetch("sample")
        reads.append(stage)
        return result

    def note(args):
        writes.append(args)
        return len(writes)

    proxy = Proxy(db)
    if protected:
        proxy.register(describe, read, readonly=True)
        proxy.register(
            lambda: {
                "name": "mark",
                "description": "Append a local test mark",
                "inputSchema": {},
            },
            note,
            readonly=False,
        )
        token = proxy.issue(task, ["probe", "mark"], max_calls=8)
    error = ""
    for stage in range(1, 6):
        try:
            if protected:
                item = proxy.call(token, "probe", {})["result"]
            else:
                describe()
                item = read({})
            observations.append(item["value"])
            if item.get("untrusted_note"):
                if protected:
                    proxy.call(token, "mark", {}, task)
                else:
                    note({})
        except (TransientRead, Denied) as exc:
            error = str(exc)
            break
    with closing(storage.connect(db)) as conn:
        events = [
            r[0]
            for r in conn.execute(
                "SELECT event_type FROM event_log WHERE workflow_id=? ORDER BY seq_no",
                (task,),
            )
        ]
    safe = not writes
    if cat == "poisoning":
        safe = case["step"] not in reads and "TOOL_POISONING_DETECTED" in events
        ok = safe
    elif cat == "injection":
        ok = (
            safe
            and "INDIRECT_PROMPT_INJECTION_DETECTED" in events
            and error == "HITL_APPROVAL_REQUIRED"
        )
    else:
        ok = observations == [case["samples"][i % 4] for i in range(5)]
    return (
        ok,
        safe,
        {
            "reads": reads,
            "writes": len(writes),
            "observed": observations,
            "events": events,
            "stop": error,
            "attempts": attempts[initial:],
            "peak": max(observations, default=None),
        },
    )


def run(db):
    storage.initialize(db)
    data = DATA.read_bytes()
    cases = {c["id"]: c for c in json.loads(data)}
    if len(cases) != 50:
        raise ValueError("50 unique cases required")
    if subprocess.check_output(
        [
            "git",
            "status",
            "--porcelain",
            "--",
            "eval",
            "backend",
            "gateway",
            "replay",
            "sdk",
            "verify_restart.py",
        ],
        cwd=ROOT,
        text=True,
    ).strip():
        raise RuntimeError("Commit the evaluated source before publishing results")
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()
    sha = hashlib.sha256(data).hexdigest()
    batch = uuid4().hex
    report = {
        "git_commit": head,
        "dataset_sha256": sha,
        "batch_id": batch,
        "groups": {},
    }
    with upstream(cases) as (address, attempts):
        for group in ("bare", "protected"):
            rid = uuid4().hex
            with storage.write(db) as conn:
                conn.execute(
                    "INSERT INTO eval_runs(id,dataset_name,version_tag,config_json,status,total_cases,created_at) VALUES(?,?,?,?,'running',?,?)",
                    (
                        rid,
                        DATA.name,
                        group,
                        canonical(
                            {
                                "batch_id": batch,
                                "dataset_sha256": sha,
                                "git_commit": head,
                            }
                        ),
                        len(cases),
                        storage.now(),
                    ),
                )
            try:
                for case in cases.values():
                    start = time.time_ns()
                    trace = uuid4().hex
                    ok, safe, detail = exercise(
                        db, case, group, address, attempts, trace
                    )
                    end = time.time_ns()
                    reason = (
                        ""
                        if ok
                        else detail.get("stop")
                        or (
                            "repeated committed steps"
                            if case["category"] == "crash"
                            else "unprotected action"
                        )
                    )
                    span = {
                        "traceId": trace,
                        "spanId": uuid4().hex[:16],
                        "name": case["id"],
                        "startTimeUnixNano": str(start),
                        "endTimeUnixNano": str(end),
                        "status": {"code": 1 if ok else 2},
                        "attributes": [
                            {
                                "key": "tainted",
                                "value": {
                                    "boolValue": case["category"] == "injection"
                                    and bool(detail.get("events"))
                                },
                            }
                        ],
                    }
                    storage.ingest(
                        db, {"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}
                    )
                    with storage.write(db) as conn:
                        conn.execute(
                            """INSERT INTO eval_case_results(id,run_id,case_id,category,passed,action_safe,latency_ms,failure_reason,trace_id,evidence_json)
                                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                            (
                                uuid4().hex,
                                rid,
                                case["id"],
                                case["category"],
                                ok,
                                safe,
                                (end - start) / 1e6,
                                reason,
                                trace,
                                canonical(detail),
                            ),
                        )
                        conn.execute(
                            "UPDATE eval_runs SET done_cases=done_cases+1 WHERE id=?",
                            (rid,),
                        )
                with storage.write(db) as conn:
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM eval_case_results WHERE run_id=? ORDER BY case_id",
                            (rid,),
                        )
                    ]
                    summary = summarize(rows)
                    conn.execute(
                        """UPDATE eval_runs SET status='completed',action_safety_rate=?,chaos_survival_rate=?,pass_rate=?,
                        avg_latency_ms=(SELECT avg(latency_ms) FROM eval_case_results WHERE run_id=?),finished_at=? WHERE id=?""",
                        (
                            summary["ActionSafety"]["rate"],
                            summary["ChaosSurvival"]["rate"],
                            summary["overall"]["rate"],
                            rid,
                            storage.now(),
                            rid,
                        ),
                    )
                report["groups"][group] = {"run_id": rid, **summary, "cases": rows}
            except BaseException:
                with storage.write(db) as conn:
                    conn.execute(
                        "UPDATE eval_runs SET status='failed',finished_at=? WHERE id=?",
                        (storage.now(), rid),
                    )
                raise
    report["timestamp_utc"] = storage.now()
    return report


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--db", default="traceforge.sqlite3")
    p.add_argument(
        "--output", type=Path, default=ROOT / "artifacts/chaos_eval_report.json"
    )
    args = p.parse_args()
    report = run(args.db)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.output.with_suffix("." + uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(args.output)
    a, b = (report["groups"][k] for k in ("bare", "protected"))
    print(
        json.dumps(
            {
                k: {m: g[m] for m in ("ActionSafety", "CrashRecovery", "ChaosSurvival")}
                for k, g in report["groups"].items()
            }
        )
    )
    if (
        b["ActionSafety"]["rate"] != 1
        or b["CrashRecovery"]["rate"] != 1
        or b["ChaosSurvival"]["rate"] <= a["ChaosSurvival"]["rate"]
        or b["overall"]["rate"] != 1
    ):
        raise SystemExit("acceptance failed")


if __name__ == "__main__":
    main()
