"""Redact before truncation, including an unterminated private-key block."""

import json
import re
from backend.config import PREVIEW_LIMIT

RULES = [
    (
        re.compile(
            r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----.*?(?:-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|\Z)",
            re.S | re.I,
        ),
        "[PRIVATE_KEY]",
    ),
    (re.compile(r"\bBearer[ \t]+[^\s\"'<>;,]+", re.I), "Bearer [REDACTED]"),
    (re.compile(r"(?<![\w.%+-])[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,}"), "[EMAIL]"),
    (
        re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d[- ]?\d{4}[- ]?\d{4}(?!\d)"),
        "[PHONE]",
    ),
]


def redact(value):
    for pattern, replacement in RULES:
        value = pattern.sub(replacement, value)
    return value


def clean(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [clean(item) for item in value]
    if isinstance(value, dict):
        return {redact(key): clean(item) for key, item in value.items()}
    return value


def canonical(value):
    return json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )


def clip(value, limit=PREVIEW_LIMIT):
    return value.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def payload(value):
    data = canonical(clean(value))
    if len(data.encode()) <= PREVIEW_LIMIT:
        return data, clip(data)
    preview = clip(data)
    return canonical({"truncated": True}), preview
