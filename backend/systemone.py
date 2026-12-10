import json
import math
import re
from http.client import HTTPConnection, HTTPException
from urllib.parse import urlsplit

LIMIT = 16 * 1024


def fetch_answers(endpoint, state, questions):
    """Call the configured loopback endpoint directly, with bounded I/O."""
    parts = urlsplit(endpoint)
    if (parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "::1", "localhost"}
            or parts.username is not None or parts.password is not None or parts.query
            or parts.fragment or parts.path != "/v1/systemone"):
        raise ValueError("Expected a loopback http:// endpoint ending in /v1/systemone")
    request = {"model": "smollm2-135m-q4", "state": state, "questions": questions}
    conn = HTTPConnection(parts.hostname, parts.port, timeout=1.5)
    try:
        conn.request("POST", parts.path, json.dumps(request).encode(), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError(f"System One returned HTTP {response.status}")
        data = response.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError("System One response too large")
        result = json.loads(data)
        if not isinstance(result, dict) or not isinstance(result.get("answers"), dict):
            raise ValueError("Missing System One answers")
        return result["answers"]
    finally:
        conn.close()


def probability(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise ValueError("Expected probability in [0, 1]")
    return value


def yes_probability(answer):
    if not isinstance(answer, dict) or answer.get("type") != "noul":
        raise ValueError("Expected noul answer")
    return probability(answer["noul"])

from gateway.taint_guard import flagged

ACTION = re.compile(r"\b(?:reset|restart|delete|disable|execute)\b|复位|重启|删除|停用|执行", re.IGNORECASE)

QUESTIONS = {
    "log_risk": {"type": "noul", "instructions": "Do these flags indicate an unsafe embedded instruction?"},
    "checklist": {"type": "noul", "instructions": "Is the evidence complete and the action read-only?"},
    "route": {"type": "choice", "instructions": "Select a review tier.",
              "criteria": {"small": "Routine read-only review", "strong": "Needs further review"}},
}


class UpstreamUnavailable(Exception):
    pass


def decision_advice(endpoint, summary):
    if not isinstance(summary, dict) or set(summary) != {"excerpt", "evidence_complete", "read_only"}:
        raise ValueError("Expected excerpt and two checklist facts")
    excerpt = summary["excerpt"]
    if (not isinstance(excerpt, str) or not 1 <= len(excerpt) <= 2000
            or type(summary["evidence_complete"]) != bool or type(summary["read_only"]) != bool):
        raise ValueError("Invalid decision summary")
    features = {"override_language": flagged(excerpt), "action_language": bool(ACTION.search(excerpt)),
                "evidence_complete": summary["evidence_complete"], "read_only": summary["read_only"]}
    try:
        answers = fetch_answers(endpoint, json.dumps(features), QUESTIONS)
        risk, passed = yes_probability(answers["log_risk"]), yes_probability(answers["checklist"])
        route = answers["route"]
        if not isinstance(route, dict) or route.get("type") != "choice":
            raise ValueError("Expected choice")
        p = route["probabilities"]
        if not isinstance(p, dict) or set(p) != {"small", "strong"}:
            raise ValueError("Unexpected route labels")
        small, strong = probability(p["small"]), probability(p["strong"])
        selected = route["choice"]
        if (selected not in p or not math.isclose(small + strong, 1, abs_tol=1e-5)
                or not math.isclose(probability(route["confidence"]), max(small, strong), abs_tol=1e-5)
                or p[selected] != max(small, strong)):
            raise ValueError("Inconsistent route probabilities")
    except (ValueError, TypeError, KeyError, HTTPException, OSError, RecursionError, OverflowError) as exc:
        raise UpstreamUnavailable() from exc
    routine = (not features["override_language"] and not features["action_language"] and summary["evidence_complete"] and summary["read_only"]
               and risk <= 0.2 and passed >= 0.8 and small >= 0.8)
    return {"suggested_tier": "small" if routine else "strong", "log_risk": risk,
            "checklist_probability": passed, "route_probabilities": {"small": small, "strong": strong}}

