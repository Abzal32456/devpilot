"""Fail CI when a JUnit report contains skipped tests or too few tests.

A skipped docker test proves nothing about the sandbox, so CI treats any skip as a failure
(`--min-tests` guards against a run that silently collected almost nothing).
"""

import argparse
import sys
import xml.etree.ElementTree as ET


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("report")
    parser.add_argument("--min-tests", type=int, default=1)
    args = parser.parse_args()

    root = ET.parse(args.report).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    tests = sum(int(s.get("tests", 0)) for s in suites)
    skipped = sum(int(s.get("skipped", 0)) for s in suites)
    failed = sum(int(s.get("failures", 0)) + int(s.get("errors", 0)) for s in suites)
    print(f"{args.report}: {tests} tests, {skipped} skipped, {failed} failed")
    if skipped:
        names = [
            f"{c.get('classname')}::{c.get('name')}"
            for c in root.iter("testcase")
            if c.find("skipped") is not None
        ]
        print("SKIPPED (not allowed in CI):\n  " + "\n  ".join(names))
        return 1
    if tests < args.min_tests:
        print(f"only {tests} tests ran, expected at least {args.min_tests}")
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
