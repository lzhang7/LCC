"""Per-task git worktree management (§5, §11) — isolation so nothing touches the main branch.

Each task gets its own worktree under <repo>/.git/codecrew-worktrees/<task_id> on a new branch
`codecrew/<task_id>` cut from HEAD. The Flow never pushes; it produces a diff + report for review.
All git invocations are read-only except `create_worktree` / `remove_worktree`, which operate
only inside the target repo's .git directory.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

WORKTREE_DIR = "codecrew-worktrees"
BRANCH_PREFIX = "codecrew/"


class WorktreeError(RuntimeError):
    pass


def _git(repo: str | Path, *args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
    if shutil.which("git") is None:
        raise WorktreeError("git is not available on PATH — worktree isolation requires git")
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise WorktreeError(f"git {' '.join(args)} timed out after {timeout}s") from exc


def is_git_repo(path: str | Path) -> bool:
    """True if path is inside a git work tree (or the repo root itself)."""
    try:
        result = _git(path, "rev-parse", "--is-inside-work-tree")
    except WorktreeError:
        return False
    return result.returncode == 0 and result.stdout.strip() == "true"


def worktree_path(repo: str | Path, task_id: str) -> Path:
    repo = Path(repo).resolve()
    return repo / ".git" / WORKTREE_DIR / task_id


def create_worktree(repo: str | Path, task_id: str, base_dir: str | Path | None = None) -> Path:
    """Create a per-task worktree on branch codecrew/<task_id> cut from HEAD. Returns the path.

    Raises WorktreeError with a clear message if the repo is not a git repository, the task id
    is unsafe, or the worktree already exists (never silently reused).
    """
    repo = Path(repo).resolve()
    if not repo.is_dir():
        raise WorktreeError(f"target repo is not a directory: {repo}")
    if not is_git_repo(repo):
        raise WorktreeError(f"target repo is not a git repository: {repo} — worktree isolation requires git (§11)")
    safe_id = "".join(c for c in task_id if c.isalnum() or c in "-_")
    if not safe_id:
        raise WorktreeError(f"task id {task_id!r} contains no usable characters for a worktree path")
    branch = f"{BRANCH_PREFIX}{safe_id}"
    dest = Path(base_dir).resolve() / safe_id if base_dir else worktree_path(repo, safe_id)
    if dest.exists():
        raise WorktreeError(f"worktree already exists at {dest} — refusing to reuse it (remove it first or pick another task id)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    result = _git(repo, "worktree", "add", str(dest), "-b", branch)
    if result.returncode != 0:
        # fall back to detached HEAD if the branch already exists (e.g. a previous run left it)
        result = _git(repo, "worktree", "add", str(dest), "--detach")
        if result.returncode != 0:
            raise WorktreeError(f"git worktree add failed: {result.stderr.strip() or result.stdout.strip()}")
    return dest


def remove_worktree(repo: str | Path, path: str | Path) -> None:
    """Remove a worktree (force — it may contain uncommitted changes; the branch is kept for review)."""
    repo = Path(repo).resolve()
    dest = Path(path).resolve()
    result = _git(repo, "worktree", "remove", str(dest), "--force")
    if result.returncode != 0:
        raise WorktreeError(f"git worktree remove failed: {result.stderr.strip() or result.stdout.strip()}")


def git_diff(path: str | Path, max_bytes: int = 20000) -> str:
    """Read-only diff of the worktree vs HEAD (bounded). Empty string if clean or unavailable."""
    result = _git(path, "diff", "HEAD")
    out = result.stdout if result.returncode == 0 else ""
    return out[:max_bytes]


def git_status(path: str | Path, max_bytes: int = 10000) -> str:
    """Read-only `git status --short` of the worktree (bounded)."""
    result = _git(path, "status", "--short")
    out = result.stdout if result.returncode == 0 else ""
    return out[:max_bytes]
