"""Dump the OpenAPI schema (input for openapi-typescript).

Usage: export_openapi.py [OUTPUT]   default: packages/shared-types/openapi.json
Bytes are written as-is (LF, UTF-8) on every OS so the committed file can be compared byte-for-byte.
"""

import json
import sys
from pathlib import Path

from app.core.config import REPO_ROOT
from app.main import app

DEFAULT_OUT = REPO_ROOT / "packages" / "shared-types" / "openapi.json"


def render() -> bytes:
    return (json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n").encode("utf-8")


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUT
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(render())
    print(f"wrote {out}")
