"""Fail CI when a JUnit report contains skipped tests or too few tests.

A skipped docker test proves nothing about the sandbox, so CI treats any skip as a failure, with ONE
exception: a test marked `requires_cloud_vm(reason=...)` (it can only be verified on a cloud VM).
Those skips are listed in the output so the report shows what was NOT verified.
A strict `xfail` (junit records it as "skipped", type pytest.xfail) is a KNOWN OPEN hole with a
written plan (e.g. the egress filter): it is allowed but listed loudly; if it ever starts passing,
strict mode makes pytest fail the run, so it cannot rot silently.
`--min-tests` guards against a run that silently collected almost nothing.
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

    allowed, forbidden, known_open = [], [], []
    for case in root.iter("testcase"):
        if case.find("skipped") is None:
            continue
        name = f"{case.get('classname')}::{case.get('name')}"
        if case.find("skipped").get("type") == "pytest.xfail":
            known_open.append(f"{name}  [{case.find('skipped').get('message')}]")
            continue
        reasons = [
            p.get("value") for p in case.iter("property") if p.get("name") == "requires_cloud_vm"
        ]
        if reasons:
            allowed.append(f"{name}  [{reasons[0]}]")
        else:
            forbidden.append(name)
    if allowed:
        print("SKIPPED, allowed (marker requires_cloud_vm) - NOT VERIFIED in this run:")
        print("  " + "\n  ".join(allowed))
    if known_open:
        print("KNOWN OPEN (strict xfail, hole NOT closed):")
        print("  " + "\n  ".join(known_open))
    if forbidden:
        print("SKIPPED (not allowed in CI):\n  " + "\n  ".join(forbidden))
        return 1
    if tests < args.min_tests:
        print(f"only {tests} tests ran, expected at least {args.min_tests}")
        return 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
