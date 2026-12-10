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
    config = json.loads((folder / "config.json").read_text())
    states = store.resume_workflow("diagnosis") if config["protected"] else {}
    for step, name in enumerate(TOOLS, 1):
        if step in states:
            continue
        request = {"tool": name, "prior": states, "phase": run, "pid": os.getpid()}
        with urlopen(
            Request(url, data=json.dumps(request).encode()), timeout=5
        ) as reply:
            result = json.load(reply)
        if config["protected"]:
            store.complete("diagnosis", step, digest([name, states]), result)
        elif step == 5:
            (folder / "final.json").write_text(json.dumps(result))
        states[step] = result
        if step == config["cut"] and run == "initial":
            (folder / "committed").touch()
            threading.Event().wait()


def measure(*, protected=True, cut=3, peak=31, limit=28):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "config.json").write_text(
            json.dumps({"protected": protected, "cut": cut})
        )
        (folder / "samples.json").write_text(json.dumps([18, 24, peak, 22]))
        (folder / "limit.json").write_text(str(limit))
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
                        if sorted(before) != (
                            list(range(1, cut + 1)) if protected else []
                        ):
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

        final = end[5] if protected else json.loads((folder / "final.json").read_text())
        assert (
            exitcode != 0
            and counts("initial") == [int(i < cut) for i in range(5)]
            and counts("resumed") == [int(i >= cut or not protected) for i in range(5)]
        )
        assert final == {
            "peak": peak,
            "limit": limit,
            "alert": peak > limit,
        }
        return {
            "kill_method": "Popen.kill",
            "killed_exit_code": exitcode,
            "kill_after_step": cut,
            "calls": calls,
            "initial_calls": counts("initial"),
            "resumed_calls": counts("resumed"),
            "final": final,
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
