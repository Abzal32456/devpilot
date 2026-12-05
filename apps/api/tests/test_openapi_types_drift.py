"""The committed OpenAPI file and the generated TS types must be byte-identical to a fresh generation.

Both artifacts are regenerated into a temp dir with the real tools (scripts/export_openapi.py and
openapi-typescript) and compared byte-for-byte with the committed ones. Not a skip when pnpm is
missing: a drift check that silently does not run is worse than none.

Fix a failure with:  pnpm gen:types   (then commit packages/shared-types).
"""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.config import REPO_ROOT

SHARED = REPO_ROOT / "packages" / "shared-types"
API_DIR = REPO_ROOT / "apps" / "api"
FILES = ("openapi.json", "api.d.ts")


def committed_path(name: str, base: Path = SHARED) -> Path:
    return base / ("src/api.d.ts" if name == "api.d.ts" else name)


def regenerate(out: Path) -> None:
    """Same two steps as `pnpm gen:types`, but into `out` instead of the working tree."""
    out.mkdir(parents=True, exist_ok=True)
    spec = out / "openapi.json"
    subprocess.run([sys.executable, "scripts/export_openapi.py", str(spec)], cwd=API_DIR, check=True,
                   capture_output=True, text=True)
    pnpm = shutil.which("pnpm")
    assert pnpm, "pnpm is required for the types drift check (CI installs it; locally: corepack enable)"
    subprocess.run([pnpm, "--filter", "@devpilot/shared-types", "exec", "openapi-typescript", str(spec),
                    "-o", str(out / "api.d.ts")], cwd=REPO_ROOT, check=True, capture_output=True, text=True)


def drifted(committed_dir: Path, fresh_dir: Path) -> list[str]:
    """Names of the artifacts whose committed bytes differ from the freshly generated ones."""
    return [n for n in FILES
            if committed_path(n, committed_dir).read_bytes() != (fresh_dir / n).read_bytes()]


@pytest.fixture(scope="module")
def fresh(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("openapi-fresh")
    regenerate(out)
    return out


def test_committed_artifacts_are_byte_identical_to_a_fresh_generation(fresh):
    assert drifted(SHARED, fresh) == [], "stale generated files: run `pnpm gen:types` and commit"


def test_a_one_field_change_in_api_d_ts_is_detected(fresh, tmp_path):
    """Mutation check: prove the comparison can fail (a test that cannot fail proves nothing)."""
    mutated = tmp_path / "shared-types"
    (mutated / "src").mkdir(parents=True)
    shutil.copy(SHARED / "openapi.json", mutated / "openapi.json")
    ts = (SHARED / "src" / "api.d.ts").read_bytes()
    needle = b"file_count: number | null;"
    assert needle in ts, "mutation target moved; pick another field"
    (mutated / "src" / "api.d.ts").write_bytes(ts.replace(needle, b"file_count: number;", 1))
    assert drifted(mutated, fresh) == ["api.d.ts"]


def test_a_one_field_change_in_openapi_json_is_detected(fresh, tmp_path):
    mutated = tmp_path / "shared-types"
    (mutated / "src").mkdir(parents=True)
    shutil.copy(SHARED / "src" / "api.d.ts", mutated / "src" / "api.d.ts")
    spec = (SHARED / "openapi.json").read_bytes()
    assert b'"scanned_at"' in spec
    (mutated / "openapi.json").write_bytes(spec.replace(b'"scanned_at"', b'"scanned_at_x"', 1))
    assert drifted(mutated, fresh) == ["openapi.json"]
