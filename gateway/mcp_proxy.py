"""Trusted host registers adapters and issues capabilities. Callers supply no policy flags."""

import base64
import hashlib
import hmac
import json
import secrets
import time

from backend.storage import now, write
from backend.systemone import decision_advice, UpstreamUnavailable
from gateway.taint_guard import flagged
from sdk.pii_redactor import canonical, clean


class Denied(Exception):
    def __init__(self, code, request_id=None):
        super().__init__(code)
        self.code = code
        self.request_id = request_id


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def definition(source):
    return {k: source[k] for k in ("name", "description", "inputSchema")}


def event(db, task, kind, ref, data, tainted=False):
    db.execute(
        """INSERT INTO event_log(workflow_id,seq_no,event_type,input_hash,payload_json,tainted,created_at)
                  SELECT ?,coalesce(max(seq_no),0)+1,?,?,?,?,? FROM event_log WHERE workflow_id=?""",
        (task, kind, ref, canonical(clean(data)), int(tainted), now(), task),
    )


class Proxy:
    def __init__(self, path, signing_key=None, *, systemone_url=None):
        self.systemone_url = systemone_url
        self.path = path
        self.secret = signing_key or secrets.token_bytes(32)
        self.adapters = {}

    def register(self, describe, execute, *, readonly):
        spec = definition(describe())
        name = spec["name"]
        if type(readonly) is not bool or not isinstance(name, str) or not name:
            raise ValueError("registration")
        stamp = digest(spec)
        with write(self.path) as db:
            db.execute(
                "INSERT INTO mcp_tool_pins VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
                (name, stamp, readonly, canonical(clean(spec)), now()),
            )
            pin = db.execute(
                "SELECT schema_sha256,is_readonly FROM mcp_tool_pins WHERE tool_name=?",
                (name,),
            ).fetchone()
            if tuple(pin) != (stamp, readonly):
                raise Denied("TOOL_POISONING_DETECTED")
        self.adapters[name] = (describe, execute)

    def issue(self, task_id, allowed_tools, arg_constraints=None, max_calls=1, ttl=120):
        if (
            not isinstance(task_id, str)
            or not task_id
            or not allowed_tools
            or not set(allowed_tools) <= self.adapters.keys()
        ):
            raise ValueError("scope")
        if (
            type(max_calls) is not int
            or max_calls < 1
            or type(ttl) is not int
            or not 1 <= ttl <= 300
        ):
            raise ValueError("limits")
        constraints = arg_constraints or {}
        if (
            not isinstance(constraints, dict)
            or not set(constraints) <= set(allowed_tools)
            or any(not isinstance(v, dict) for v in constraints.values())
        ):
            raise ValueError("constraints")
        claims = dict(
            jti=secrets.token_hex(16),
            task_id=task_id,
            allowed_tools=sorted(set(allowed_tools)),
            arg_constraints=constraints,
            max_calls=max_calls,
            exp=int(time.time()) + ttl,
        )
        data = base64.urlsafe_b64encode(canonical(claims).encode()).decode()
        sig = hmac.digest(self.secret, data.encode(), "sha256").hex()
        with write(self.path) as db:
            db.execute(
                "INSERT INTO capability_tokens(jti,task_id,allowed_tools_json,max_calls,expires_at,created_at) VALUES(?,?,?,?,?,?)",
                (
                    claims["jti"],
                    task_id,
                    canonical(claims["allowed_tools"]),
                    max_calls,
                    str(claims["exp"]),
                    now(),
                ),
            )
        return data + "." + sig

    def authenticate(self, token):
        try:
            data, sig = token.split(".")
            if not hmac.compare_digest(
                hmac.digest(self.secret, data.encode(), "sha256").hex(), sig
            ):
                raise ValueError()
            return json.loads(base64.urlsafe_b64decode(data))
        except (AttributeError, TypeError, ValueError):
            raise Denied("INVALID_CAPABILITY") from None

    def approve(self, request_id):
        """Trusted operator entry; HTTP callers must separately authenticate."""
        with write(self.path) as db:
            pending = db.execute(
                "SELECT workflow_id FROM event_log WHERE event_type='HITL_APPROVAL_REQUIRED' AND input_hash=?",
                (request_id,),
            ).fetchone()
            if not pending:
                raise Denied("UNKNOWN_APPROVAL")
            event(db, pending[0], "APPROVAL_GRANTED", request_id, {})

    def call(self, token, name, args, idempotency_key=None, *, readonly_required=False):
        if not isinstance(args, dict):
            raise Denied("INVALID_ARGUMENTS")
        args = json.loads(canonical(args))
        claims = self.authenticate(token)
        task, jti = claims["task_id"], claims["jti"]
        identity = (task, name, idempotency_key)
        arg_hash = digest(args)
        adapter = self.adapters.get(name)
        if adapter is None or name not in claims["allowed_tools"]:
            raise Denied("TOOL_NOT_ALLOWED")
        constraints = claims["arg_constraints"]
        if name in constraints and canonical(args) != canonical(constraints[name]):
            raise Denied("ARGUMENTS_NOT_ALLOWED")
        if time.time() >= claims["exp"]:
            raise Denied("INVALID_CAPABILITY")
        describe, execute = adapter
        observed_hash = digest(definition(describe()))
        with write(self.path) as db:
            cap = db.execute(
                "SELECT * FROM capability_tokens WHERE jti=?", (jti,)
            ).fetchone()
            if not cap or cap["revoked"] or time.time() >= claims["exp"]:
                raise Denied("INVALID_CAPABILITY")
            pin = db.execute(
                "SELECT * FROM mcp_tool_pins WHERE tool_name=?", (name,)
            ).fetchone()
            if (
                not pin
                or self.adapters.get(name) is not adapter
                or observed_hash != pin["schema_sha256"]
            ):
                event(db, task, "TOOL_POISONING_DETECTED", arg_hash, {"tool": name})
                db.commit()
                raise Denied("TOOL_POISONING_DETECTED")
            if time.time() >= claims["exp"]:
                raise Denied("INVALID_CAPABILITY")
            readonly = pin["is_readonly"]
            if readonly_required and not readonly:
                raise Denied("READONLY_REQUIRED")
            if not readonly:
                if not isinstance(idempotency_key, str) or not idempotency_key:
                    raise Denied("IDEMPOTENCY_KEY_REQUIRED")
                prior = db.execute(
                    "SELECT * FROM idempotency_ledger WHERE task_id=? AND tool_name=? AND idempotency_key=?",
                    identity,
                ).fetchone()
                if prior:
                    if prior["args_hash"] != arg_hash:
                        raise Denied("IDEMPOTENCY_CONFLICT")
                    if prior["state"] != "done":
                        raise Denied("OUTCOME_UNCONFIRMED")
                    return json.loads(prior["result_json"])
            if cap["used_calls"] >= claims["max_calls"]:
                raise Denied("QUOTA_EXCEEDED")
            is_tainted = bool(
                db.execute(
                    "SELECT 1 FROM event_log WHERE workflow_id=? AND tainted=1 LIMIT 1",
                    (task,),
                ).fetchone()
            )
            if not readonly and is_tainted:
                ref = digest([jti, *identity, arg_hash, pin["schema_sha256"]])
                if not db.execute(
                    "SELECT 1 FROM event_log WHERE workflow_id=? AND input_hash=? AND event_type='APPROVAL_GRANTED'",
                    (task, ref),
                ).fetchone():
                    event(
                        db,
                        task,
                        "HITL_APPROVAL_REQUIRED",
                        ref,
                        {"tool": name, "args": args, "key": idempotency_key},
                        True,
                    )
                    db.commit()
                    raise Denied("HITL_APPROVAL_REQUIRED", ref)
            db.execute(
                "UPDATE capability_tokens SET used_calls=used_calls+1 WHERE jti=?",
                (jti,),
            )
            if readonly:
                event(db, task, "EXTERNAL_READ", arg_hash, {"tool": name}, True)
            else:
                db.execute(
                    "INSERT INTO idempotency_ledger(task_id,tool_name,idempotency_key,args_hash,state,result_json,created_at) VALUES(?,?,?,?,'pending','null',?)",
                    (*identity, arg_hash, now()),
                )
        result = clean(execute(args))
        if readonly:
            text = canonical(result)
            if flagged(text):
                with write(self.path) as db:
                    event(
                        db,
                        task,
                        "INDIRECT_PROMPT_INJECTION_DETECTED",
                        arg_hash,
                        {"tool": name},
                        True,
                    )
            answer = {"result": result, "tainted": True}
            if self.systemone_url:
                try:
                    answer["system_one_advice"] = decision_advice(
                        self.systemone_url,
                        {
                            "excerpt": text[:2000],
                            "read_only": True,
                            "evidence_complete": result is not None
                            and len(text) <= 2000,
                        },
                    )
                except UpstreamUnavailable:
                    pass
            return answer
        with write(self.path) as db:
            answer = {"result": result, "tainted": is_tainted}
            db.execute(
                "UPDATE idempotency_ledger SET state='done',result_json=? WHERE task_id=? AND tool_name=? AND idempotency_key=?",
                (canonical(answer), *identity),
            )
            return answer
