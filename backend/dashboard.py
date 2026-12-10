from contextlib import closing
from backend.storage import connect

SECURITY = (
    "TOOL_POISONING_DETECTED",
    "INDIRECT_PROMPT_INJECTION_DETECTED",
    "HITL_APPROVAL_REQUIRED",
    "APPROVAL_GRANTED",
)


def read(path, route):
    with closing(connect(path)) as db, db:
        db.execute("BEGIN")

        def rows(sql, args=()):
            return [dict(r) for r in db.execute(sql, args)]

        if route == "/healthz":
            return {
                "ok": db.execute("SELECT count(*) FROM otel_traces").fetchone()[0] >= 0
            }
        if route == "/api/v1/recordings":
            return rows(
                "SELECT substr(workflow_id,8) AS trace_id,max(created_at) AS latest FROM event_log WHERE event_type='TRANSPORT_RESULT' AND workflow_id LIKE 'record:%' GROUP BY workflow_id ORDER BY latest DESC LIMIT 100"
            )
        if route == "/api/v1/events":
            return rows(
                "SELECT workflow_id,seq_no,event_type,created_at FROM event_log ORDER BY id DESC LIMIT 150"
            )
        if route == "/api/v1/security/events":
            return rows(
                "SELECT id,workflow_id,event_type,input_hash AS request_id,created_at,tainted FROM event_log WHERE event_type IN (?,?,?,?) ORDER BY id DESC LIMIT 300",
                SECURITY,
            )
        if route == "/api/v1/eval-runs":
            return rows("SELECT * FROM eval_runs ORDER BY created_at DESC LIMIT 100")
        if route.startswith("/api/v1/eval-runs/"):
            rid = route.rsplit("/", 1)[-1]
            run = rows("SELECT * FROM eval_runs WHERE id=?", (rid,))
            if not run:
                raise LookupError()
            return dict(
                **run[0],
                cases=rows(
                    "SELECT * FROM eval_case_results WHERE run_id=? ORDER BY case_id",
                    (rid,),
                ),
            )
        if route == "/api/v1/finops/summary":
            cache = rows(
                "SELECT count(*) AS entries,coalesce(sum(hit_count),0) AS cache_hits,coalesce(sum(saved_tokens_unit*hit_count),0) AS saved_units FROM semantic_cache"
            )[0]
            return dict(
                **cache,
                span_cache_hits=db.execute(
                    "SELECT count(*) FROM otel_spans WHERE cache_hit=1"
                ).fetchone()[0],
                routes=rows(
                    "SELECT route_tier,count(*) AS calls FROM otel_spans WHERE route_tier IN ('small','strong') GROUP BY route_tier"
                ),
            )
        raise LookupError()
