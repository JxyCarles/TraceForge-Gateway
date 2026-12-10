"""Kill after the third durable commit and count real HTTP tool calls in the parent."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

from backend.storage import initialize
from gateway.mcp_proxy import digest
from replay.event_store import EventStore

TOOLS = ("read_samples", "peak", "read_limits", "over_limit", "diagnosis")


def worker(folder, url, run):
    store = EventStore(folder / "events.db")
    states = store.resume_workflow("diagnosis")
    for step, name in enumerate(TOOLS, 1):
        if step in states:
            continue
        request = {"tool": name, "prior": states, "phase": run, "pid": os.getpid()}
        with urlopen(
            Request(url, data=json.dumps(request).encode()), timeout=5
        ) as reply:
            result = json.load(reply)
        store.complete("diagnosis", step, digest([name, states]), result)
        states[step] = result
        if step == 3 and run == "initial":
            (folder / "committed").touch()
            threading.Event().wait()


def measure():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "samples.json").write_text("[18,24,31,22]")
        (folder / "limit.json").write_text("28")
        initialize(folder / "events.db")
        calls = []

        def execute(name, prior):
            if name == "read_samples":
                return json.loads((folder / "samples.json").read_text())
            if name == "peak":
                return max(prior["1"])
            if name == "read_limits":
                return json.loads((folder / "limit.json").read_text())
            if name == "over_limit":
                return prior["2"] > prior["3"]
            if name == "diagnosis":
                return {"peak": prior["2"], "limit": prior["3"], "alert": prior["4"]}
            raise ValueError(name)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append({k: req[k] for k in ("phase", "pid", "tool")})
                result = execute(req["tool"], req["prior"])
                data = json.dumps(result).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as api:
            t = threading.Thread(
                target=api.serve_forever, kwargs={"poll_interval": 0.01}
            )
            t.start()
            args = [
                sys.executable,
                "-B",
                str(Path(__file__).resolve()),
                "--worker",
                str(folder),
                "http://%s:%d" % api.server_address,
            ]
            try:
                with subprocess.Popen([*args, "initial"]) as child:
                    try:
                        deadline = time.monotonic() + 15
                        while not (folder / "committed").exists():
                            if child.poll() is not None or time.monotonic() > deadline:
                                raise RuntimeError("worker failed before third commit")
                            time.sleep(0.01)
                        before = EventStore(folder / "events.db").resume_workflow(
                            "diagnosis"
                        )
                        if sorted(before) != [1, 2, 3]:
                            raise AssertionError(before)
                    finally:
                        child.kill()
                        exitcode = child.wait(timeout=5)
                subprocess.run([*args, "resumed"], check=True, timeout=20)
            finally:
                api.shutdown()
                t.join()
        end = EventStore(folder / "events.db").resume_workflow("diagnosis")

        def counts(phase):
            return [
                sum(r["phase"] == phase and r["tool"] == tool for r in calls)
                for tool in TOOLS
            ]

        assert (
            exitcode != 0
            and counts("initial") == [1, 1, 1, 0, 0]
            and counts("resumed") == [0, 0, 0, 1, 1]
        )
        assert sorted(end) == [1, 2, 3, 4, 5] and end[5] == {
            "peak": 31,
            "limit": 28,
            "alert": True,
        }
        return {
            "kill_method": "Popen.kill",
            "killed_exit_code": exitcode,
            "kill_after_step": len(before),
            "calls": calls,
            "initial_calls": counts("initial"),
            "resumed_calls": counts("resumed"),
            "final": end[5],
        }


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("run without -O")
    cli = argparse.ArgumentParser()
    cli.add_argument("--worker", nargs=3)
    args = cli.parse_args()
    if args.worker:
        folder, url, run = args.worker
        worker(Path(folder), url, run)
    else:
        print(json.dumps(measure()))
