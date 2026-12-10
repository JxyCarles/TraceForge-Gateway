import json
import os
import platform
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from tests.test_gateway import GatewayTests
from tests.test_phase3 import Phase3

ROOT = Path(__file__).resolve().parent


def main():
    if not __debug__:
        raise SystemExit("Run without -O")
    suite = unittest.defaultTestLoader.discover(
        str(ROOT / "tests"), top_level_dir=str(ROOT)
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise SystemExit(1)
    if set(GatewayTests.evidence) != {
        "pinning",
        "capability",
        "taint_hitl",
        "idempotency",
    }:
        raise RuntimeError("Incomplete evidence")

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(ROOT), *args], text=True
        ).strip()

    if git(
        "status",
        "--porcelain",
        "--",
        "backend",
        "gateway",
        "sdk",
        "tests",
        "replay",
        "eval",
        "tools",
        "frontend",
        "Dockerfile",
        "compose.yaml",
        "verify_restart.py",
        "verify.py",
        "collector.py",
    ):
        raise RuntimeError("Commit tested source before exporting audit evidence")
    report = dict(
        timestamp_utc=datetime.now(timezone.utc).isoformat(),
        git_commit=git("rev-parse", "HEAD"),
        python=sys.version,
        host=platform.platform(),
        host_cpu_model=platform.processor(),
        tests_run=result.testsRun,
        security_checks=GatewayTests.evidence,
    )
    process = subprocess.run(
        [sys.executable, "-B", str(ROOT / "verify_restart.py")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if process.returncode:
        raise RuntimeError(process.stderr)
    restart = json.loads(process.stdout)
    if set(Phase3.evidence) != {"compression", "finops", "replay"}:
        raise RuntimeError("Incomplete Phase 3 evidence")
    phase3 = {k: v for k, v in report.items() if k != "security_checks"}
    phase3.update(Phase3.evidence, restart=restart)
    for name, data in [("security_audit", report), ("phase3_replay_finops", phase3)]:
        target = ROOT / "artifacts" / (name + ".json")
        target.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, delete=False
        ) as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(f.name, target)
    print(
        "Verified",
        result.testsRun,
        "tests;",
        len(GatewayTests.evidence),
        "security checks;",
        report["git_commit"],
    )


if __name__ == "__main__":
    main()
