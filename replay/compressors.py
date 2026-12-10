"""Compress structured diagnostic messages without discarding distinct observations."""

from sdk.pii_redactor import canonical


def compress(messages, strategy, window=4):
    if strategy == "full":
        return list(messages)
    if strategy == "sliding_window":
        if window < 1:
            raise ValueError("window")
        return list(messages[-window:])
    if strategy != "rule_summary":
        raise ValueError("unknown strategy")
    out = []
    for message in messages:
        if message.get("role") != "tool":
            out.append(message)
            continue
        # Only collapse consecutive identical observations. Preserve order, count and bounds.
        obs = {k: v for k, v in message.items() if k != "timestamp"}
        if out and "observation" in out[-1] and out[-1]["observation"] == obs:
            out[-1]["count"] += 1
            out[-1]["last"] = message.get("timestamp")
        else:
            out.append(
                {
                    "observation": obs,
                    "count": 1,
                    "first": message.get("timestamp"),
                    "last": message.get("timestamp"),
                }
            )
    return out


def count_tokens(messages):
    # ByT5 uses one token per UTF-8 byte (no EOS/padding in this content-only comparison).
    return len(canonical(messages).encode("utf-8"))
