"""Repository inventory: the only analysis done in Phase 2.2 (languages/LOC/manifests come later).

Runs inside the analyzer container: `--network=none`, read-only root, the clone mounted READ-ONLY at
/work. It must be safe on hostile input:

* never follows symlinks (a link is never opened, hashed or listed; links that leave the repository
  root are counted and reported as a warning);
* never opens anything but regular files (FIFOs/devices/sockets are skipped, so no blocking reads);
* hard limits on file count, total bytes and output size.

Output is NDJSON on stdout, one JSON object per line, diagnostics on stderr:

    {"type":"file","path":"src/a.py","sha256":"...","size":12,"is_binary":false}
    ...
    {"type":"summary","file_count":N,"total_bytes":B,"commit_sha":...,"default_branch":...,
     "warnings":[...]}                       # success, exit code 0
    {"type":"error","code":"too_large","message":"..."}   # a limit was hit, exit code 2
"""

import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

MAX_FILES = 20_000
MAX_TOTAL_BYTES = 200 * 1024 * 1024
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_PATH_LEN = 1024
MAX_WARNINGS = 20

SKIP_DIRS = {".git"}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/@+-]{1,255}$")

EXIT_OK = 0
EXIT_LIMIT = 2


@dataclass(frozen=True)
class Limits:
    max_files: int = MAX_FILES
    max_total_bytes: int = MAX_TOTAL_BYTES
    max_output_bytes: int = MAX_OUTPUT_BYTES


class LimitExceeded(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _is_inside(root: Path, target: Path) -> bool:
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _hash_file(path: Path) -> tuple[str, bool]:
    """sha256 of a regular file and whether it looks binary (NUL in the first 8 KiB)."""
    digest = hashlib.sha256()
    binary = False
    with open(path, "rb") as fh:
        first = True
        while chunk := fh.read(1 << 16):
            if first:
                binary = b"\x00" in chunk[:8192]
                first = False
            digest.update(chunk)
    return digest.hexdigest(), binary


def read_meta(meta_path: Path) -> tuple[str | None, str | None]:
    """commit sha + branch written by clone.sh next to the checkout; anything odd -> None."""
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    sha, branch = data.get("commit_sha"), data.get("default_branch")
    sha = sha if isinstance(sha, str) and SHA_RE.match(sha) else None
    branch = branch if isinstance(branch, str) and BRANCH_RE.match(branch) else None
    return sha, branch


def scan(
    root: Path, limits: Limits = Limits(), meta_path: Path | None = None
) -> Iterator[dict]:
    """Yield file records, then one summary. Raises LimitExceeded when a limit is hit."""
    root = root.resolve()
    warnings: list[str] = []
    counters = {"symlinks": 0, "symlinks_outside": 0, "special": 0, "skipped": 0}
    file_count = 0
    total_bytes = 0

    def warn(msg: str) -> None:
        if len(warnings) < MAX_WARNINGS:
            warnings.append(msg)

    # followlinks=False: symlinked directories are listed in dirnames but never descended into.
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        base = Path(dirpath)
        for name in sorted(filenames + [d for d in dirnames if (base / d).is_symlink()]):
            full = base / name
            try:
                st = os.lstat(full)
            except OSError:
                counters["skipped"] += 1
                continue

            if stat.S_ISLNK(st.st_mode):
                counters["symlinks"] += 1
                if not _is_inside(root, Path(os.path.realpath(full))):
                    counters["symlinks_outside"] += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                counters["special"] += 1
                continue

            rel = full.relative_to(root).as_posix()
            try:
                rel.encode("utf-8")
            except UnicodeEncodeError:
                counters["skipped"] += 1
                warn("a file with a non-UTF-8 name was skipped")
                continue
            if len(rel) > MAX_PATH_LEN:
                counters["skipped"] += 1
                warn("a file with a path longer than 1024 characters was skipped")
                continue

            file_count += 1
            total_bytes += st.st_size
            if file_count > limits.max_files:
                raise LimitExceeded(
                    "too_many_files", f"The repository has more than {limits.max_files} files."
                )
            if total_bytes > limits.max_total_bytes:
                mib = limits.max_total_bytes // (1024 * 1024)
                raise LimitExceeded("too_large", f"The repository is larger than {mib} MiB.")

            try:
                sha, binary = _hash_file(full)
            except OSError:
                file_count -= 1
                total_bytes -= st.st_size
                counters["skipped"] += 1
                warn(f"{rel}: unreadable, skipped")
                continue
            yield {
                "type": "file",
                "path": rel,
                "sha256": sha,
                "size": st.st_size,
                "is_binary": binary,
            }

    if file_count == 0:
        raise LimitExceeded("empty_repository", "The repository has no files.")
    if counters["symlinks"]:
        out = counters["symlinks_outside"]
        n = counters["symlinks"]
        warn(f"{n} symlinks were not followed ({out} point outside the repository)")
    if counters["special"]:
        warn(f"{counters['special']} special files (devices, pipes, sockets) were skipped")

    sha, branch = read_meta(meta_path) if meta_path else (None, None)
    yield {
        "type": "summary",
        "file_count": file_count,
        "total_bytes": total_bytes,
        "commit_sha": sha,
        "default_branch": branch,
        "warnings": warnings,
        "symlinks_skipped": counters["symlinks"],
    }


def run(root: Path, out, meta_path: Path | None = None, limits: Limits = Limits()) -> int:
    written = 0
    try:
        for record in scan(root, limits, meta_path):
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            written += len(line.encode("utf-8"))
            if written > limits.max_output_bytes:
                raise LimitExceeded("analyze_output_too_large", "The analysis output is too large.")
            out.write(line)
    except LimitExceeded as exc:
        out.write(json.dumps({"type": "error", "code": exc.code, "message": exc.message}) + "\n")
        out.flush()
        return EXIT_LIMIT
    out.flush()
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (1, 2):
        print("usage: python -m devpilot_analyzer.scan <repo_dir> [meta.json]", file=sys.stderr)
        return 64
    root = Path(argv[0])
    meta = Path(argv[1]) if len(argv) == 2 else None
    sys.stdout.reconfigure(encoding="utf-8", errors="strict")
    return run(root, sys.stdout, meta)


if __name__ == "__main__":
    raise SystemExit(main())
