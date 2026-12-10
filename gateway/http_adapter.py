"""Adapter for a trusted stateless MCP HTTP server with JSON responses."""

import json
import secrets
from contextvars import ContextVar
from urllib.request import ProxyHandler, Request, build_opener

from sdk.otel_exporter import NoRedirect


trace_header = ContextVar("trace_header", default="")


class HttpTool:
    def __init__(self, url, name):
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
        with self.opener.open(request, timeout=1.5) as response:
            data = response.read(262145)
        if len(data) > 262144:
            raise ValueError("upstream response too large")
        obj = json.loads(data)
        if obj.get("id") != rid or obj.get("jsonrpc") != "2.0" or "error" in obj:
            raise RuntimeError("invalid upstream response")
        return obj["result"]

    def describe(self):
        tools = self.rpc("tools/list", {})["tools"]
        matches = [t for t in tools if t["name"] == self.name]
        if len(matches) != 1:
            raise RuntimeError("tool not available")
        return matches[0]

    def execute(self, args):
        return self.rpc("tools/call", {"name": self.name, "arguments": args})
