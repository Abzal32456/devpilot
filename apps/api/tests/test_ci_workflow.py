"""The CI workflow is part of the safety net: guard the properties that make it meaningful."""

import subprocess
import sys
import textwrap
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github/workflows/ci.yml"
CI = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
SCRIPT = REPO_ROOT / "scripts/ci_assert_no_skips.py"


def steps_text(job: str) -> str:
    return "\n".join(str(s.get("run", "")) for s in CI["jobs"][job]["steps"])


def test_linux_runner_and_a_docker_job_that_runs_every_docker_test():
    assert CI["jobs"]["docker-tests"]["runs-on"] == "ubuntu-latest"
    text = steps_text("docker-tests")
    assert "pytest -m docker apps/api/tests/sandbox_real" in text
    assert "docker compose -f infra/docker-compose.yml up -d --wait postgres redis" in text
    assert CI["jobs"]["docker-tests"]["env"]["EXPECT_PLAIN_LINUX_DAEMON"] == "1"


def test_skipping_docker_tests_is_impossible_in_ci():
    assert "ALLOW_SKIP_DOCKER" not in WORKFLOW.read_text(encoding="utf-8").replace(
        "# deliberately NOT set anywhere in CI: ALLOW_SKIP_DOCKER", "")
    assert "ci_assert_no_skips.py junit-docker.xml" in steps_text("docker-tests")
    assert "ci_assert_no_skips.py junit-unit.xml" in steps_text("lint-and-unit")


def test_unit_job_has_what_the_types_drift_test_needs():
    """test_openapi_types_drift runs pnpm + openapi-typescript; without them it would fail (never skip)."""
    steps = CI["jobs"]["lint-and-unit"]["steps"]
    uses = [str(s.get("uses", "")) for s in steps]
    assert any(u.startswith("pnpm/action-setup@") for u in uses)
    assert any(u.startswith("actions/setup-node@") for u in uses)
    install = "pnpm install --frozen-lockfile --filter @devpilot/shared-types"
    assert install in steps_text("lint-and-unit")
    runs = [str(s.get("run", "")) for s in steps]
    assert next(i for i, r in enumerate(runs) if install in r) < next(i for i, r in enumerate(runs) if "pytest" in r)


def test_the_whole_stack_is_smoke_tested_on_linux_without_the_dev_override():
    text = steps_text("compose-smoke")
    assert "smoke_sandbox.py" in text and "docker-compose.override.yml" not in text


def test_compose_smoke_migrates_first_and_dumps_states_and_all_logs_on_failure():
    steps = CI["jobs"]["compose-smoke"]["steps"]
    runs = [str(s.get("run", "")) for s in steps]
    migrate_at = next(i for i, r in enumerate(runs) if "migrate" in r and "up --build" in r)
    smoke_at = next(i for i, r in enumerate(runs) if "smoke_sandbox.py" in r)
    assert migrate_at < smoke_at and "--exit-code-from migrate" in runs[migrate_at]
    logs = [s for s in steps if "logs --no-color --tail=200" in str(s.get("run", ""))]
    assert len(logs) == 1 and logs[0]["if"] == "failure()"
    assert "--profile app ps -a" in logs[0]["run"]  # states first (exit codes), then logs of ALL services
    last_line = logs[0]["run"].strip().splitlines()[-1]
    assert last_line.endswith("--tail=200")  # no service names after it: ALL services
    assert steps.index(logs[0]) < len(steps) - 1  # before the final `down -v`
    assert "down -v" in runs[-1]


def run_script(tmp_path, xml: str, *args: str):
    report = tmp_path / "r.xml"
    report.write_text(textwrap.dedent(xml), encoding="utf-8")
    return subprocess.run([sys.executable, str(SCRIPT), str(report), *args],
                          capture_output=True, text=True)


def test_the_skip_gate_fails_on_a_skip_and_passes_a_clean_report(tmp_path):
    clean = '<testsuites><testsuite tests="3" skipped="0" failures="0" errors="0">' \
            '<testcase classname="a" name="b"/></testsuite></testsuites>'
    assert run_script(tmp_path, clean, "--min-tests", "3").returncode == 0

    skipped = '<testsuites><testsuite tests="3" skipped="1" failures="0" errors="0">' \
              '<testcase classname="a" name="b"><skipped/></testcase></testsuite></testsuites>'
    proc = run_script(tmp_path, skipped)
    assert proc.returncode == 1 and "a::b" in proc.stdout

    assert run_script(tmp_path, clean, "--min-tests", "99").returncode == 1  # too few tests


def test_only_marked_cloud_vm_skips_are_allowed_and_they_are_listed(tmp_path):
    marked = (
        '<testsuites><testsuite tests="2" skipped="1" failures="0" errors="0">'
        '<testcase classname="a" name="ok"/>'
        '<testcase classname="a" name="meta"><properties>'
        '<property name="requires_cloud_vm" value="needs IMDS"/></properties><skipped/></testcase>'
        "</testsuite></testsuites>"
    )
    proc = run_script(tmp_path, marked, "--min-tests", "2")
    assert proc.returncode == 0
    assert "a::meta" in proc.stdout and "needs IMDS" in proc.stdout and "NOT VERIFIED" in proc.stdout

    mixed = marked.replace('<testcase classname="a" name="ok"/>', '<testcase classname="a" name="ok"><skipped/></testcase>')
    proc = run_script(tmp_path, mixed)
    assert proc.returncode == 1 and "not allowed" in proc.stdout and "a::ok" in proc.stdout


def test_strict_xfail_is_listed_as_known_open_but_a_plain_skip_still_fails(tmp_path):
    xf = (
        '<testsuites><testsuite tests="2" skipped="1" failures="0" errors="0">'
        '<testcase classname="a" name="ok"/>'
        '<testcase classname="a" name="hole"><skipped type="pytest.xfail" message="not implemented"/>'
        "</testcase></testsuite></testsuites>"
    )
    proc = run_script(tmp_path, xf, "--min-tests", "2")
    assert proc.returncode == 0
    assert "KNOWN OPEN" in proc.stdout and "a::hole" in proc.stdout and "not implemented" in proc.stdout

    plain = xf.replace('<skipped type="pytest.xfail" message="not implemented"/>', '<skipped type="pytest.skip"/>')
    proc = run_script(tmp_path, plain)
    assert proc.returncode == 1 and "a::hole" in proc.stdout


def test_the_real_metadata_test_carries_the_marker_with_a_reason():
    source = (REPO_ROOT / "apps/api/tests/sandbox_real/test_egress.py").read_text(encoding="utf-8")
    assert "pytest.mark.requires_cloud_vm(" in source and "reason=" in source
