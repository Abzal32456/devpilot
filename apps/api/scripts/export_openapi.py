"""Dump the OpenAPI schema to packages/shared-types/openapi.json (input for openapi-typescript)."""

import json

from app.core.config import REPO_ROOT
from app.main import app

OUT = REPO_ROOT / "packages" / "shared-types" / "openapi.json"

if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")
