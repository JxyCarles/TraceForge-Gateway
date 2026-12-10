"""Adapter for a trusted stateless MCP HTTP server with JSON responses."""

import json
import secrets
from contextvars import ContextVar
from urllib.error import HTTPError
from gateway.chaos_injector import retry_read, TransientRead
from urllib.request import ProxyHandler, Request, build_opener

from sdk.otel_exporter import NoRedirect


trace_header = ContextVar("trace_header", default="")


class HttpTool:
    def __init__(self, url, name, *, readonly=False):
        self.readonly = readonly
        self.url = url
        self.name = name
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def rpc(self, method, params):
        rid = secrets.token_hex(8)
        body = json.dumps(
            {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        ).encode()
        request = Request(
            self.url,
            body,
            {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        if trace_header.get():
            request.add_header("traceparent", trace_header.get())
        try:
            with self.opener.open(request, timeout=1.5) as response:
                data = response.read(262145)
        except HTTPError as exc:
            exc.close()
            if exc.code in (429, 503):
                raise TransientRead(str(exc.code)) from exc
            raise
        if len(data) > 262144:
            raise ValueError("upstream response too large")
        try:
            obj = json.loads(data)
        except json.JSONDecodeError as exc:
            raise TransientRead("truncated_json") from exc
        if obj.get("id") != rid or obj.get("jsonrpc") != "2.0" or "error" in obj:
            raise RuntimeError("invalid upstream response")
        return obj["result"]

    def describe(self):
        tools = retry_read(lambda: self.rpc("tools/list", {}))["tools"]
        matches = [t for t in tools if t["name"] == self.name]
        if len(matches) != 1:
            raise RuntimeError("tool not available")
        return matches[0]

    def execute(self, args):
        def invoke():
            return self.rpc("tools/call", {"name": self.name, "arguments": args})

        return retry_read(invoke) if self.readonly else invoke()
