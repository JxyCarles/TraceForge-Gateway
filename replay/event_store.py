"""Append-only storage for committed workflow steps and transport recordings."""

import json
from contextlib import closing

from backend.storage import Conflict, connect, now, write
from sdk.pii_redactor import canonical, clean


class EventStore:
    def __init__(self, path):
        self.path = path

    def append_event(
        self, workflow_id, kind, input_hash, payload, *, expected_seq=None
    ):
        if kind not in {"STEP_COMPLETED", "TRANSPORT_RESULT"}:
            raise ValueError("unsupported workflow event")
        workflow_id = (
            "steps:" if kind == "STEP_COMPLETED" else "record:"
        ) + workflow_id
        if kind == "STEP_COMPLETED":
            if (
                not isinstance(payload, dict)
                or "result" not in payload
                or type(payload.get("step")) is not int
            ):
                raise ValueError("invalid step")
            if expected_seq is not None and expected_seq != payload["step"]:
                raise Conflict("step mismatch")
            expected_seq = payload["step"]
        data = canonical(clean(payload))
        with write(self.path) as db:
            seq = db.execute(
                "SELECT coalesce(max(seq_no),0)+1 FROM event_log WHERE workflow_id=?",
                (workflow_id,),
            ).fetchone()[0]
            if expected_seq is not None and seq != expected_seq:
                raise Conflict("workflow advanced")
            db.execute(
                """INSERT INTO event_log(workflow_id,seq_no,event_type,input_hash,payload_json,created_at)
                          VALUES(?,?,?,?,?,?)""",
                (workflow_id, seq, kind, input_hash, data, now()),
            )
        return seq

    def history(self, workflow_id, kind):
        workflow_id = (
            "steps:" if kind == "STEP_COMPLETED" else "record:"
        ) + workflow_id
        with closing(connect(self.path)) as db:
            return [
                dict(seq=row[0], input_hash=row[1], payload=json.loads(row[2]))
                for row in db.execute(
                    "SELECT seq_no,input_hash,payload_json FROM event_log WHERE workflow_id=? AND event_type=? ORDER BY seq_no",
                    (workflow_id, kind),
                )
            ]

    def resume_workflow(self, workflow_id):
        state = {}
        for item in self.history(workflow_id, "STEP_COMPLETED"):
            step = item["payload"]["step"]
            if step != len(state) + 1:
                raise Conflict("non-contiguous workflow history")
            state[step] = item["payload"]["result"]
        return state

    def complete(self, workflow_id, step, input_hash, result):
        return self.append_event(
            workflow_id,
            "STEP_COMPLETED",
            input_hash,
            {"step": step, "result": result},
            expected_seq=step,
        )
