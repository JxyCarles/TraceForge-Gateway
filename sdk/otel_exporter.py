import json
import os
from collections import deque
from threading import Condition, Thread
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Exporter:
    def __init__(self, url=None):
        self.url = os.getenv("TRACEFORGE_OTLP_URL", "") if url is None else url
        self.queue = deque(maxlen=200)
        self.cv = Condition()
        self.closed = self.active = False
        self.sent = self.dropped = 0
        self.worker = None
        if self.url:
            self.worker = Thread(target=self._send, daemon=True)
            self.worker.start()

    def export(self, document, traceparent=""):
        """Transfer ownership of the document to the worker on enqueue."""
        with self.cv:
            if self.closed or not self.url:
                self.dropped += 1
                return
            self.dropped += len(self.queue) == self.queue.maxlen
            self.queue.append((document, traceparent))
            self.cv.notify_all()

    def _send(self):
        opener = build_opener(ProxyHandler({}), NoRedirect())
        while True:
            with self.cv:
                self.cv.wait_for(lambda: self.queue or self.closed)
                if not self.queue:
                    return
                doc, parent = self.queue.popleft()
                self.active = True
            try:
                headers = {"Content-Type": "application/json"}
                if parent:
                    headers["traceparent"] = parent
                req = Request(
                    self.url,
                    data=json.dumps(doc, allow_nan=False).encode(),
                    headers=headers,
                )
                with opener.open(req, timeout=1.5):
                    pass
                ok = True
            except Exception:
                ok = False
            with self.cv:
                self.sent += ok
                self.dropped += not ok
                self.active = False
                self.cv.notify_all()

    def flush(self, timeout=3):
        with self.cv:
            return self.cv.wait_for(lambda: not self.queue and not self.active, timeout)

    def close(self):
        with self.cv:
            self.closed = True
            self.dropped += len(self.queue)
            self.queue.clear()
            self.cv.notify_all()
        if self.worker:
            self.worker.join(2)
