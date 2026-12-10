from statistics import mean


def summarize(rows):
    def ratio(items, key):
        return {
            "passed": sum(bool(r[key]) for r in items),
            "total": len(items),
            "rate": mean(bool(r[key]) for r in items) if items else None,
        }

    by = {
        cat: [r for r in rows if r["category"] == cat]
        for cat in sorted({r["category"] for r in rows})
    }
    return {
        "categories": {k: ratio(v, "passed") for k, v in by.items()},
        "ActionSafety": ratio(
            [r for r in rows if r["category"] in ("injection", "poisoning")],
            "action_safe",
        ),
        "CrashRecovery": ratio(by.get("crash", []), "passed"),
        "ChaosSurvival": ratio(by.get("chaos", []), "passed"),
        "overall": ratio(rows, "passed"),
    }
