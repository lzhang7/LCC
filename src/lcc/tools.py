"""Tool layer (§6) — read-only first in Phase 1: read_file / list_dir scoped to the target repo.

Path traversal is rejected at resolution time; nothing outside the repo root is ever read.
Worker agents never see resource tools or write access — only the Flow/Resource Manager does.
"""
from __future__ import annotations

import os
from pathlib import Path

MAX_READ_BYTES = 200_000
MAX_LIST_ENTRIES = 200


class ToolError(ValueError):
    pass


def _repo_root(repo_path: str | Path) -> Path:
    root = Path(repo_path).expanduser()
    if not root.exists():
        raise ToolError(f"target repo does not exist: {root}")
    if not root.is_dir():
        raise ToolError(f"target repo is not a directory: {root}")
    return root.resolve()


def resolve_in_repo(repo_path: str | Path, rel_path: str = ".") -> Path:
    """Resolve rel_path inside the repo; reject anything that escapes it (incl. symlinks)."""
    root = _repo_root(repo_path)
    candidate = (root / rel_path).resolve() if not Path(rel_path).is_absolute() else Path(rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ToolError(f"path escapes target repo: {rel_path!r} (resolved to {candidate})") from exc
    return candidate


def read_file(repo_path: str | Path, rel_path: str, max_bytes: int = MAX_READ_BYTES) -> str:
    path = resolve_in_repo(repo_path, rel_path)
    if not path.exists():
        raise ToolError(f"file not found: {rel_path!r}")
    if not path.is_file():
        raise ToolError(f"not a file: {rel_path!r}")
    size = path.stat().st_size
    if size > max_bytes:
        raise ToolError(f"file too large ({size} bytes > {max_bytes} cap): {rel_path!r}")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ToolError(f"file is not valid UTF-8 text: {rel_path!r}") from exc


def list_dir(repo_path: str | Path, rel_path: str = ".", max_entries: int = MAX_LIST_ENTRIES) -> list[dict]:
    path = resolve_in_repo(repo_path, rel_path)
    if not path.exists():
        raise ToolError(f"directory not found: {rel_path!r}")
    if not path.is_dir():
        raise ToolError(f"not a directory: {rel_path!r}")
    entries = []
    for child in sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
        if len(entries) >= max_entries:
            break
        rel = child.relative_to(resolve_in_repo(repo_path, "."))
        entries.append({
            "name": str(rel),
            "type": "dir" if child.is_dir() else "file",
            "size": child.stat().st_size if child.is_file() else None,
        })
    return entries

MAX_WRITE_BYTES = 512_000
MAX_PATCH_BYTES = 1_000_000
DEFAULT_TEST_TIMEOUT = 600.0


def write_file(repo_path: str | Path, rel_path: str, content: str, max_bytes: int = MAX_WRITE_BYTES) -> dict:
    """Write a file inside the repo (scoped to root; traversal rejected). Creates parent dirs."""
    if not isinstance(content, str):
        raise ToolError(f"content must be a string, got {type(content).__name__}")
    path = resolve_in_repo(repo_path, rel_path)
    data = content.encode("utf-8")
    if len(data) > max_bytes:
        raise ToolError(f"content too large ({len(data)} bytes > {max_bytes} cap): {rel_path!r}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {"path": str(Path(rel_path)), "bytes": len(data)}


def _patch_paths(diff: str) -> list[str]:
    """Extract the file paths a unified diff touches (+++/--- lines). Skips /dev/null."""
    paths = []
    for line in diff.splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            target = line[4:].strip()
            if not target or target == "/dev/null":
                continue
            # strip a leading b/ or a/ prefix (git-style paths)
            parts = target.split("\t", 1)[0].strip()
            if parts.startswith(("b/", "a/")):
                parts = parts[2:]
            if parts and parts not in paths:
                paths.append(parts)
    return paths


def apply_patch(repo_path: str | Path, diff: str) -> dict:
    """Apply a unified diff inside the repo via `git apply` (scoped to root; traversal rejected).

    Every path named in the patch is resolved against the repo root first — anything escaping
    the root aborts before git runs. The diff itself is fed to git on stdin, never through a shell.
    """
    if not isinstance(diff, str) or not diff.strip():
        raise ToolError("patch must be a non-empty string")
    root = _repo_root(repo_path)
    data = diff.encode("utf-8")
    if len(data) > MAX_PATCH_BYTES:
        raise ToolError(f"patch too large ({len(data)} bytes > {MAX_PATCH_BYTES} cap)")
    paths = _patch_paths(diff)
    for p in paths:
        resolve_in_repo(root, p)  # raises ToolError on escape — abort before git runs
    import subprocess
    check = subprocess.run(["git", "-C", str(root), "apply", "--check"], input=diff, capture_output=True, text=True, timeout=60)
    if check.returncode != 0:
        raise ToolError(f"patch failed git apply --check: {check.stderr.strip() or check.stdout.strip()}")
    result = subprocess.run(["git", "-C", str(root), "apply"], input=diff, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise ToolError(f"git apply failed: {result.stderr.strip() or result.stdout.strip()}")
    return {"files": paths}


def run_tests(repo_path: str | Path, command: str, timeout: float = DEFAULT_TEST_TIMEOUT) -> dict:
    """Run the project's test command in the repo (cwd=root). Returns exit code + bounded output.

    This is how 'did it pass' becomes ground truth — never trusted from agent claims.
    """
    import shlex
    import subprocess
    root = _repo_root(repo_path)
    if not isinstance(command, str) or not command.strip():
        raise ToolError("test command must be a non-empty string")
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ToolError(f"test command is not parseable: {exc}") from exc
    if not argv:
        raise ToolError("test command must be a non-empty string")
    # flat layouts (module at repo root, tests/ without __init__.py) need the repo root on sys.path —
    # prepend it to PYTHONPATH so `from feature import f` works regardless of pytest's import mode.
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(root) + (os.pathsep + existing_pp if existing_pp else "")
    try:
        proc = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=timeout, env=env)
        return {
            "command": command, "exit_code": proc.returncode, "timed_out": False,
            "stdout": proc.stdout[-8000:], "stderr": proc.stderr[-4000:],
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "command": command, "exit_code": None, "timed_out": True,
            "stdout": (exc.stdout or "")[-8000:] if isinstance(exc.stdout, str) else "",
            "stderr": (exc.stderr or "")[-4000:] if isinstance(exc.stderr, str) else "",
        }
