"""The committed OpenAPI file and the generated TS types must match the API as it is now.

Fix a failure with:  pnpm gen:types   (then commit packages/shared-types).
"""

import json
import re

from app.core.config import REPO_ROOT
from app.main import app

SHARED = REPO_ROOT / "packages" / "shared-types"


def test_committed_openapi_matches_the_running_app():
    committed = json.loads((SHARED / "openapi.json").read_text(encoding="utf-8"))
    assert committed == json.loads(json.dumps(app.openapi())), "run `pnpm gen:types` and commit"


def test_generated_ts_types_cover_every_schema_and_every_path():
    spec = app.openapi()
    ts = (SHARED / "src" / "api.d.ts").read_text(encoding="utf-8")
    for name in spec["components"]["schemas"]:
        assert re.search(rf"^\s+{re.escape(name)}: ", ts, re.M), f"{name} missing from api.d.ts"
    for path in spec["paths"]:
        assert f'"{path}"' in ts, f"{path} missing from api.d.ts"
