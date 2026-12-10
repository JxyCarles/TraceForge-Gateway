"""Run the console on its normal ports, using a fresh headless Chrome profile."""

import argparse
import sqlite3
import functools
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.app import server
from backend import dashboard, storage
from contextlib import closing


def start(stack, srv):
    stack.callback(srv.server_close)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    stack.callback(t.join)
    stack.callback(srv.shutdown)


def smoke(db, exe):
    import websocket

    key = secrets.token_urlsafe(32)
    with closing(storage.connect(db)) as conn:
        trace = conn.execute(
            "SELECT trace_id FROM otel_traces WHERE name='relay.ground_fault.review' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()[0]
        expected = conn.execute(
            "SELECT count(*) FROM otel_spans WHERE trace_id=?", (trace,)
        ).fetchone()[0]
    events = dashboard.read(db, "/api/v1/security/events")
    runs = dashboard.read(db, "/api/v1/eval-runs")
    size = runs[0]["total_cases"]
    with ExitStack() as stack:
        # Exercise the approval button against a snapshot, without changing the operator's database.
        copy = (
            Path(stack.enter_context(tempfile.TemporaryDirectory())) / "browser.sqlite3"
        )
        with closing(storage.connect(db)) as src, closing(sqlite3.connect(copy)) as dst:
            src.backup(dst)
        srv = server(copy, 8868, operator_key=key, capture=True)
        from gateway.mcp_proxy import Denied

        for n, ro in (("browser_read", True), ("browser_mark", False)):
            srv.proxy.register(
                lambda n=n: {
                    "name": n,
                    "description": "Browser acceptance fixture",
                    "inputSchema": {},
                },
                lambda _: None,
                readonly=ro,
            )
        token = srv.proxy.issue(
            "browser-approval-smoke", ["browser_read", "browser_mark"], max_calls=2
        )
        srv.proxy.call(token, "browser_read", {})
        try:
            srv.proxy.call(token, "browser_mark", {}, "form")
        except Denied as exc:
            if exc.code != "HITL_APPROVAL_REQUIRED":
                raise
            ref = exc.request_id
        events = dashboard.read(copy, "/api/v1/security/events")
        start(stack, srv)
        root = Path(__file__).resolve().parents[1] / "frontend"
        start(
            stack,
            ThreadingHTTPServer(
                ("127.0.0.1", 3868),
                functools.partial(SimpleHTTPRequestHandler, directory=str(root)),
            ),
        )
        folder = Path(
            stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        )
        proc = subprocess.Popen(
            [
                exe,
                "--headless=new",
                "--disable-gpu",
                "--disable-extensions",
                "--no-first-run",
                "--disable-background-networking",
                "--remote-debugging-port=0",
                "--user-data-dir=" + str(folder),
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        def stop():
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=10)

        stack.callback(stop)
        deadline = time.monotonic() + 12
        portfile = folder / "DevToolsActivePort"
        while not portfile.exists():
            if time.monotonic() > deadline:
                raise TimeoutError("Chrome launch")
            time.sleep(0.05)
        port = portfile.read_text().splitlines()[0]
        with urlopen("http://127.0.0.1:" + port + "/json/list", timeout=3) as r:
            tab = next(x for x in json.load(r) if x["type"] == "page")
        ws = websocket.create_connection(
            tab["webSocketDebuggerUrl"], timeout=8, suppress_origin=True
        )
        stack.callback(ws.close)
        errors = []
        seq = 0

        def send(method, **params):
            nonlocal seq
            seq += 1
            ws.send(json.dumps({"id": seq, "method": method, "params": params}))
            while True:
                msg = json.loads(ws.recv())
                m = msg.get("method")
                p = msg.get("params", {})
                if (
                    m == "Runtime.exceptionThrown"
                    or (m == "Runtime.consoleAPICalled" and p["type"] == "error")
                    or (m == "Log.entryAdded" and p["entry"]["level"] == "error")
                ):
                    errors.append(m)
                if msg.get("id") == seq:
                    if "error" in msg:
                        raise RuntimeError(msg["error"])
                    return msg["result"]

        def js(expr):
            res = send(
                "Runtime.evaluate",
                expression=expr,
                returnByValue=True,
                awaitPromise=True,
            )
            if "exceptionDetails" in res:
                raise RuntimeError("DOM interaction failed")
            return res["result"].get("value")

        def until(expr):
            deadline = time.monotonic() + 8
            while not js(expr):
                if time.monotonic() > deadline:
                    raise TimeoutError(expr)
                time.sleep(0.05)

        for domain in ("Runtime", "Log", "Page"):
            send(domain + ".enable")
        send("Page.navigate", url="http://127.0.0.1:3868/")
        until("document.querySelector('#status')?.textContent.includes('在线')")
        js(
            f"document.querySelector('#trace').value={json.dumps(trace)}; document.querySelector('#trace').dispatchEvent(new Event('change'))"
        )
        until(
            f"document.querySelectorAll('#timeline tbody tr').length==={expected} && document.querySelector('#payload').textContent.includes('0x0402')"
        )
        js("document.querySelector('[data-panel=security]').click()")
        assert js("document.querySelectorAll('#audit tbody tr').length") == len(events)
        js(
            f"document.querySelector('#operator').value={json.dumps(key)};document.querySelector('#pending').click()"
        )
        until("document.querySelector('#approvals').textContent.length>0")
        js(
            "Array.from(document.querySelectorAll('#approvals tr')).find(x=>x.textContent.includes('browser-approval-smoke')).querySelector('button').click()"
        )
        until(
            "!document.querySelector('#approvals').textContent.includes('browser-approval-smoke')"
        )
        with closing(storage.connect(copy)) as conn:
            assert (
                conn.execute(
                    "SELECT count(*) FROM event_log WHERE event_type='APPROVAL_GRANTED' AND input_hash=?",
                    (ref,),
                ).fetchone()[0]
                == 1
            )
        js("document.querySelector('[data-panel=replay]').click()")
        js(
            f"document.querySelector('#forkTrace').value={json.dumps(trace)}; document.querySelector('#forkKey').value={json.dumps(key)}; document.querySelector('#fork').click()"
        )
        until("document.querySelector('#diff').textContent.includes('exact_hit')")
        replay = js("document.querySelectorAll('#diff tbody tr').length")
        js("document.querySelector('[data-panel=eval]').click()")
        until(f"document.querySelectorAll('#matrix tbody tr').length==={size}")
        assert js(
            "document.querySelector('#finops').textContent.includes('节省单位') && document.querySelector('#error').textContent===''"
        )
        if errors:
            raise AssertionError(errors)
        result = {
            "browser": send("Browser.getVersion")["product"],
            "trace_id": trace,
            "spans": expected,
            "security_rows": len(events),
            "replay_rows": replay,
            "matrix_rows": size,
            "console_errors": len(errors),
            "approval_button_verified": True,
        }
        try:
            send("Browser.close")
        except (websocket.WebSocketException, ConnectionError):
            pass
        return result


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument(
        "--chrome",
        default=os.getenv(
            "CHROME_PATH", "C:/Program Files/Google/Chrome/Application/chrome.exe"
        ),
    )
    args = p.parse_args()
    print(json.dumps(smoke(args.db, args.chrome)))
