"""Local small/strong adapter routing with opt-in static knowledge caching."""

import json
import math
import time
import unicodedata
from collections import Counter
from contextlib import closing
from uuid import uuid4

from backend.storage import connect, ingest, now, write
from gateway.mcp_proxy import digest
from sdk.pii_redactor import canonical, clean, redact


def normalize(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def terms(text):
    padded = " " + text + " "
    return Counter(padded[i : i + 3] for i in range(len(padded) - 2))


def similarity(a, b, idf):
    def norm(v):
        return math.sqrt(sum((n * idf[k]) ** 2 for k, n in v.items()))

    denom = norm(a) * norm(b)
    return (
        sum(n * b.get(k, 0) * idf[k] ** 2 for k, n in a.items()) / denom if denom else 0
    )


class Router:
    def __init__(
        self, path, model_family, small, strong, *, threshold=0.92, confidence=0.7
    ):
        if not 0.92 <= threshold <= 1 or not 0 <= confidence <= 1:
            raise ValueError("invalid threshold")
        self.path, self.family, self.small, self.strong = (
            path,
            model_family,
            small,
            strong,
        )
        self.threshold, self.confidence = threshold, confidence

    def lookup(self, text):
        with closing(connect(self.path)) as db:
            rows = db.execute(
                "SELECT * FROM semantic_cache WHERE model_family=?", (self.family,)
            ).fetchall()
        query = terms(text)
        vectors = [json.loads(row["tfidf_vec_json"]) for row in rows]
        df = Counter()
        for vec in vectors:
            df.update(vec.keys())
        idf = {
            k: 1 + math.log((len(rows) + 1) / (1 + df[k]))
            for k in set(df) | query.keys()
        }
        best = None
        for row, vec in zip(rows, vectors):
            score = similarity(query, vec, idf)
            if score >= self.threshold and (not best or score > best[0]):
                best = (score, row)
        return best[1] if best else None

    def invoke(self, fn, prompt):
        result = fn(prompt)
        if isinstance(result, str):
            result = json.loads(result)
        if (
            not isinstance(result, dict)
            or not isinstance(result.get("answer"), str)
            or not result["answer"].strip()
        ):
            raise ValueError("model answer schema")
        confidence = result.get("confidence")
        if type(confidence) not in (int, float) or not 0 <= confidence <= 1:
            raise ValueError("confidence")
        tokens = result.get("usage_tokens", 0)
        if type(tokens) is not int or tokens < 0:
            raise ValueError("usage_tokens")
        return clean(result)

    def route(self, prompt, *, cacheable=False, high_risk=False, trace_id=None):
        if (
            not isinstance(prompt, str)
            or not prompt.strip()
            or type(cacheable) is not bool
            or type(high_risk) is not bool
        ):
            raise ValueError("route arguments")
        started = time.time_ns()
        key = normalize(prompt)
        allowed = cacheable and not high_risk and redact(prompt) == prompt
        row = self.lookup(key) if allowed else None
        if row:
            record = json.loads(row["response_json"])
            tier, result = record["tier"], record["result"]
            saved = row["saved_tokens_unit"]
            with write(self.path) as db:
                db.execute(
                    "UPDATE semantic_cache SET hit_count=hit_count+1 WHERE id=?",
                    (row["id"],),
                )
        else:
            tier = "strong" if high_risk else "small"
            saved = 0
            if tier == "small":
                try:
                    result = self.invoke(self.small, prompt)
                    if result["confidence"] < self.confidence:
                        tier = "strong"
                except (ValueError, TypeError):
                    tier = "strong"
            if tier == "strong":
                result = self.invoke(self.strong, prompt)
            if allowed and result["confidence"] >= self.confidence:
                with write(self.path) as db:
                    db.execute(
                        """INSERT INTO semantic_cache(id,model_family,normalized_prompt,tfidf_vec_json,response_json,saved_tokens_unit,created_at)
                        VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET response_json=excluded.response_json,saved_tokens_unit=excluded.saved_tokens_unit""",
                        (
                            digest([self.family, key]),
                            self.family,
                            key,
                            canonical(terms(key)),
                            canonical({"tier": tier, "result": result}),
                            result.get("usage_tokens", 0),
                            now(),
                        ),
                    )
        trace_id = trace_id or uuid4().hex
        attrs = {"gen_ai.cache.hit": bool(row), "gen_ai.route.tier": tier}
        span = {
            "traceId": trace_id,
            "spanId": uuid4().hex[:16],
            "name": "finops.route",
            "startTimeUnixNano": str(started),
            "endTimeUnixNano": str(max(started, time.time_ns())),
            "attributes": [
                {
                    "key": k,
                    "value": {"boolValue" if type(v) is bool else "stringValue": v},
                }
                for k, v in attrs.items()
            ],
        }
        ingest(self.path, {"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]})
        return {
            "result": result,
            **attrs,
            "saved_tokens_unit": saved,
            "trace_id": trace_id,
        }
