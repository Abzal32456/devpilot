import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from devpilot_analyzer import scan as scan_mod
from devpilot_analyzer.scan import LimitExceeded, Limits, scan


def make_tree(root: Path, files: dict[str, bytes | str]) -> Path:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content if isinstance(content, bytes) else content.encode())
    return root


def records(root: Path, **kw):
    return list(scan(root, **kw))


def symlink_or_skip(link: Path, target: str | Path, *, is_dir=False):
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"cannot create symlinks on this host: {exc}")


def test_inventory_lists_files_with_sha_size_and_binary_flag(tmp_path):
    make_tree(tmp_path, {"a.py": "print(1)\n", "d/b.bin": b"\x00\x01\x02", "d/e/c.md": ""})
    recs = records(tmp_path)
    files = {r["path"]: r for r in recs if r["type"] == "file"}
    assert set(files) == {"a.py", "d/b.bin", "d/e/c.md"}
    assert files["a.py"]["sha256"] == hashlib.sha256(b"print(1)\n").hexdigest()
    assert files["a.py"]["size"] == 9 and files["a.py"]["is_binary"] is False
    assert files["d/b.bin"]["is_binary"] is True
    summary = recs[-1]
    assert summary["type"] == "summary" and summary["file_count"] == 3
    assert summary["total_bytes"] == 12


def test_git_directory_is_not_inventoried(tmp_path):
    make_tree(tmp_path, {".git/config": "x", ".git/objects/aa": "y", "src/a.py": "z"})
    assert [r["path"] for r in records(tmp_path) if r["type"] == "file"] == ["src/a.py"]


def test_symlinks_are_never_followed_or_listed(tmp_path):
    root = make_tree(tmp_path / "repo", {"real.txt": "hello", "dir/inner.txt": "x"})
    outside = make_tree(tmp_path / "outside", {"secret.txt": "TOP SECRET"})
    symlink_or_skip(root / "link_in.txt", "real.txt")
    symlink_or_skip(root / "link_out.txt", outside / "secret.txt")
    symlink_or_skip(root / "link_dir_out", outside, is_dir=True)
    symlink_or_skip(root / "dir" / "loop", "..", is_dir=True)

    recs = records(root)
    paths = {r["path"] for r in recs if r["type"] == "file"}
    assert paths == {"real.txt", "dir/inner.txt"}  # nothing reached through a link
    summary = recs[-1]
    assert summary["symlinks_skipped"] == 4
    assert any("not followed" in w and "point outside" in w for w in summary["warnings"])
    assert "TOP SECRET" not in json.dumps(recs)


def test_special_files_are_skipped_without_blocking(tmp_path):
    if not hasattr(os, "mkfifo"):
        pytest.skip("no mkfifo on this platform")
    root = make_tree(tmp_path, {"a.txt": "a"})
    os.mkfifo(root / "pipe")  # opening this for reading would block forever
    recs = records(root)
    assert [r["path"] for r in recs if r["type"] == "file"] == ["a.txt"]
    assert any("special files" in w for w in recs[-1]["warnings"])


def test_too_many_files(tmp_path):
    make_tree(tmp_path, {f"f{i}": "x" for i in range(6)})
    with pytest.raises(LimitExceeded) as exc:
        records(tmp_path, limits=Limits(max_files=5))
    assert exc.value.code == "too_many_files"


def test_too_large(tmp_path):
    make_tree(tmp_path, {"a": "x" * 600, "b": "y" * 600})
    with pytest.raises(LimitExceeded) as exc:
        records(tmp_path, limits=Limits(max_total_bytes=1000))
    assert exc.value.code == "too_large"


def test_empty_repository(tmp_path):
    make_tree(tmp_path, {".git/config": "x"})
    with pytest.raises(LimitExceeded) as exc:
        records(tmp_path)
    assert exc.value.code == "empty_repository"


def test_overlong_path_is_skipped_with_a_warning(tmp_path):
    parts = "/".join(["d" * 100] * 11)  # > 1024 chars once the file name is added
    try:
        make_tree(tmp_path, {parts + "/x.txt": "x", "ok.txt": "ok"})
    except OSError:
        pytest.skip("host cannot create paths this long")
    recs = records(tmp_path)
    assert [r["path"] for r in recs if r["type"] == "file"] == ["ok.txt"]
    assert any("longer than 1024" in w for w in recs[-1]["warnings"])


def test_meta_is_validated(tmp_path):
    root = make_tree(tmp_path / "repo", {"a": "a"})
    meta = tmp_path / "meta.json"
    meta.write_text(json.dumps({"commit_sha": "a" * 40, "default_branch": "main"}))
    assert records(root, meta_path=meta)[-1]["commit_sha"] == "a" * 40
    meta.write_text(json.dumps({"commit_sha": "zz; rm -rf /", "default_branch": "x y\nz"}))
    summary = records(root, meta_path=meta)[-1]
    assert (summary["commit_sha"], summary["default_branch"]) == (None, None)
    meta.write_text("not json")
    assert records(root, meta_path=meta)[-1]["commit_sha"] is None
    meta.write_text("[1, 2]")
    assert records(root, meta_path=meta)[-1]["commit_sha"] is None


def test_run_writes_ndjson_and_error_line_with_exit_code(tmp_path):
    root = make_tree(tmp_path, {"a": "a", "b": "b", "c": "c"})
    out = io.StringIO()
    assert scan_mod.run(root, out, None, Limits(max_files=2)) == scan_mod.EXIT_LIMIT
    last = json.loads(out.getvalue().splitlines()[-1])
    assert last["type"] == "error" and last["code"] == "too_many_files"

    out = io.StringIO()
    assert scan_mod.run(root, out) == scan_mod.EXIT_OK
    lines = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [r["type"] for r in lines] == ["file", "file", "file", "summary"]


def test_output_cap(tmp_path):
    root = make_tree(tmp_path, {f"f{i}": "x" for i in range(50)})
    out = io.StringIO()
    assert scan_mod.run(root, out, None, Limits(max_output_bytes=500)) == scan_mod.EXIT_LIMIT
    assert json.loads(out.getvalue().splitlines()[-1])["type"] == "error"


def test_cli_end_to_end(tmp_path):
    root = make_tree(tmp_path, {"x/y.txt": "hi"})
    proc = subprocess.run(
        [sys.executable, "-m", "devpilot_analyzer.scan", str(root)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.splitlines()]
    assert lines[0]["path"] == "x/y.txt" and lines[-1]["type"] == "summary"
