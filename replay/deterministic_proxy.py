from backend.storage import ident
from gateway.mcp_proxy import Denied, digest
from replay.event_store import EventStore
from replay.compressors import compress
from sdk.pii_redactor import clean


class Recorder:
    def __init__(self, path):
        self.store = EventStore(path)

    def record(self, trace_id, kind, request, response):
        key = ident(trace_id, 32)
        if kind not in ("tool", "llm"):
            raise ValueError("unknown recording kind")
        return self.store.append_event(
            key,
            "TRANSPORT_RESULT",
            digest(request),
            {"kind": kind, "request": request, "response": response},
        )

    def capture(self, trace_id, kind, request, send):
        """Invoke a trusted JSON transport adapter and record the returned response."""
        response = send(request)
        self.record(trace_id, kind, request, response)
        return response

    def fork(self, trace_id, start_step, changes, readonly_call=None, strategy="full"):
        """Keep the recorded prefix. Edits use 1-based absolute step numbers."""
        if strategy not in {"full", "sliding_window", "rule_summary"}:
            raise ValueError("unknown compression strategy")
        history = self.store.history(ident(trace_id, 32), "TRANSPORT_RESULT")
        if not history:
            raise LookupError("unknown recording")
        if (
            type(start_step) is not int
            or not 1 <= start_step <= len(history)
            or not isinstance(changes, dict)
        ):
            raise ValueError("invalid fork")
        if not set(changes) <= set(map(str, range(start_step, len(history) + 1))):
            raise ValueError("change outside suffix")
        index = {}
        for row in history:
            index.setdefault((row["payload"]["kind"], row["input_hash"]), []).append(
                row
            )
        output = []
        for i, row in enumerate(history, 1):
            p = row["payload"]
            changed = str(i) in changes
            request = changes.get(str(i), p["request"])
            if not isinstance(request, dict):
                raise ValueError("invalid request")
            if (
                i >= start_step
                and strategy != "full"
                and p["kind"] == "llm"
                and isinstance(request.get("messages"), list)
            ):
                request = {
                    **request,
                    "messages": compress(request["messages"], strategy),
                }
                changed = True
            key = (p["kind"], digest(request) if changed else row["input_hash"])
            matches = index.get(key, [])
            if matches:
                # Identical inputs can yield different outputs at different occurrences.
                match = next((m for m in matches if m["seq"] == row["seq"]), matches[0])
                branch, result = "exact_hit", match["payload"]["response"]
            elif p["kind"] == "tool" and readonly_call:
                try:
                    result = clean(readonly_call(request["name"], request["arguments"]))
                    branch = "drift_readonly"
                except Denied:
                    branch, result = "drift_blocked", None
            else:
                branch, result = "drift_blocked", None
            output.append({"step": i, "branch": branch, "result": result})
            if branch == "drift_blocked":
                break
        return output
