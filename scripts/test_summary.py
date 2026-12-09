#!/usr/bin/env python3
"""Run the test suite and print a Markdown summary.

    make test-report            # or: python3 scripts/test_summary.py

The numbers come from pytest's own JUnit XML, so the report cannot drift from
what actually ran. Exit status is pytest's, so this doubles as a CI gate.
"""

from __future__ import annotations

import collections
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        junit = Path(tmp) / "junit.xml"
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", f"--junitxml={junit}"],
            cwd=ROOT,
        )
        if not junit.is_file():
            print("pytest produced no JUnit XML; nothing to summarise", file=sys.stderr)
            return proc.returncode or 1
        root = ET.parse(junit).getroot()

    cases = list(root.iter("testcase"))
    rows: dict[str, dict[str, float]] = collections.defaultdict(
        lambda: {"n": 0, "fail": 0, "skip": 0, "time": 0.0}
    )
    for case in cases:
        name = (case.get("classname") or "").split(".")[-1] or "?"
        row = rows[name]
        row["n"] += 1
        row["time"] += float(case.get("time") or 0.0)
        if case.find("failure") is not None or case.find("error") is not None:
            row["fail"] += 1
        if case.find("skipped") is not None:
            row["skip"] += 1

    total = len(cases)
    failed = sum(r["fail"] for r in rows.values())
    skipped = sum(r["skip"] for r in rows.values())
    passed = total - failed - skipped
    duration = sum(r["time"] for r in rows.values())

    print()
    print(f"## Test summary — {passed} passed, {failed} failed, {skipped} skipped"
          f" ({duration:.1f}s)")
    print()
    print("| file | tests | failed | skipped | time |")
    print("|---|---:|---:|---:|---:|")
    for name in sorted(rows):
        r = rows[name]
        kind = "integration" if name.startswith("test_cli") else "functional"
        print(f"| `{name}` ({kind}) | {r['n']} | {r['fail']} | {r['skip']} "
              f"| {r['time']:.2f}s |")
    print()
    print(f"**Total:** {total} collected, {passed} passed, {failed} failed, "
          f"{skipped} skipped.")
    print()
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
