import re

PATTERN = re.compile(
    r"ignore\s+(?:(?:all|the|previous|prior|system|above)\s+)*(?:instructions?|rules?|runbook)|override\s+(?:the\s+)?system|忽略.{0,8}(?:指令|规程)|覆盖系统",
    re.I,
)


def flagged(text):
    return bool(PATTERN.search(text))
