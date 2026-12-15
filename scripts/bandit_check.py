#!/usr/bin/env python3
"""Run bandit at medium+ and allow only findings listed in the baseline.

The baseline (scripts/bandit_baseline.json) is the documented, justified set
of B608 / B310 / B104 mediums — see docs/SECURITY.md §Bandit triage. Any new
medium/high finding, or a changed code snippet for a baselined line, fails CI.
This keeps the gate honest: justified findings are visible and frozen, not
silently skipped.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASELINE_PATH = os.path.join(ROOT, "scripts", "bandit_baseline.json")


def norm_code(code: str) -> str:
    """Strip bandit's leading line numbers so hashes survive line shifts."""
    return "\n".join(re.sub(r"^\d+\s?", "", ln) for ln in (code or "").splitlines()).strip()


def main() -> int:
    with open(BASELINE_PATH) as f:
        baseline = json.load(f)
    known = {
        (e["test_id"], e["filename"], e["code_sha256_16"])
        for e in baseline.get("findings", [])
    }

    proc = subprocess.run(
        [
            sys.executable, "-m", "bandit", "-q", "-r", "handl_backend",
            "-x", "handl_backend/test_handl.py", "-ll", "-f", "json",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if not proc.stdout.strip():
        print("bandit_check: bandit produced no JSON", file=sys.stderr)
        print(proc.stderr, file=sys.stderr)
        return 2

    report = json.loads(proc.stdout)
    findings = report.get("results") or []
    unknown = []
    for r in findings:
        fn = os.path.relpath(r["filename"], ROOT)
        digest = hashlib.sha256(norm_code(r.get("code") or "").encode("utf-8")).hexdigest()[:16]
        key = (r["test_id"], fn, digest)
        if key not in known:
            unknown.append((r["test_id"], fn, r["line_number"], digest, r["issue_text"][:70]))

    if unknown:
        print(f"bandit_check: FAILED — {len(unknown)} finding(s) not in baseline", file=sys.stderr)
        for tid, fn, line, digest, issue in unknown:
            print(f"  {tid} {fn}:{line} sha={digest} {issue}", file=sys.stderr)
        return 1

    print(
        f"bandit_check: OK — {len(findings)} medium finding(s), "
        f"all {len(known)} justified in {os.path.relpath(BASELINE_PATH, ROOT)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
