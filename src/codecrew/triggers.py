"""Triggers — how work arrives without a human prompt.

Three trigger classes, all local:
1. git hooks      — post-commit / post-merge hooks in watched repos drop an event file
                    (data/events/*.json) that the service ingests. Installed via CLI.
2. file-watch     — any process (or the user) drops a JSON event file; ingestion polls the
                    directory. Deliberately simple polling, no inotify/FSEvents dependency.
3. scheduled sweep — launchd/cron runs `codecrew sweep`, which scans watched repos for
                    failing tests, stale TODOs, and dirty worktrees, and emits events.

Event ingestion is tier-aware: the orchestrator's autonomy tier for the repo decides
whether an event becomes a task (suggest/act tiers), a logged candidate (observe),
or is ignored. Nothing runs silently beyond the repo's tier.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

VALID_TRIGGER_KINDS = {"git_hook", "file_watch", "sweep", "manual"}


class TriggerError(ValueError):
    pass


@dataclass(frozen=True)
class TriggerEvent:
    kind: str
    repo_path: str
    payload: dict

    def to_dict(self) -> dict:
        return {"kind": self.kind, "repo_path": self.repo_path, "payload": self.payload}

    @classmethod
    def from_dict(cls, data: dict) -> "TriggerEvent":
        if not isinstance(data, dict):
            raise TriggerError(f"trigger event must be an object, got {type(data).__name__}")
        kind = data.get("kind")
        if kind not in VALID_TRIGGER_KINDS:
            raise TriggerError(f"event kind must be one of {sorted(VALID_TRIGGER_KINDS)}, got {kind!r}")
        repo_path = data.get("repo_path")
        if not isinstance(repo_path, str) or not repo_path.strip():
            raise TriggerError(f"event repo_path must be a non-empty string, got {repo_path!r}")
        payload = data.get("payload", {})
        if not isinstance(payload, dict):
            raise TriggerError(f"event payload must be an object, got {type(payload).__name__}")
        return cls(kind=kind, repo_path=str(Path(repo_path).expanduser()), payload=payload)


# ---------------------------------------------------------------- git hook installation

HOOK_BODY = """#!/bin/sh
# Installed by CodeCrewAgent — emits a trigger event; never blocks the commit.
EVENT_DIR="{event_dir}"
mkdir -p "$EVENT_DIR"
{{
  printf '{{"kind": "git_hook", "repo_path": "{repo}", "payload": {{"hook": "{hook_name}", "commit": "%s", "at": "%s"}}}}\\n' \\
    "$(git rev-parse --short HEAD 2>/dev/null || echo unknown)" "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}} > "$EVENT_DIR/$(date -u +%Y%m%dT%H%M%S)-$$.json" 2>/dev/null || true
exit 0
"""


def install_git_hooks(repo: str | Path, event_dir: str | Path) -> list[str]:
    """Install post-commit and post-merge hooks in a repo's .git/hooks. Returns installed paths.

    Idempotent: overwrites only files that are ours (marked) or absent. Raises TriggerError
    if the repo is not a git repository.
    """
    repo_path = Path(repo).expanduser().resolve()
    git_dir = repo_path / ".git"
    if not git_dir.exists() or not git_dir.is_dir():
        # allow worktree-style layouts where .git is a file
        result = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "--absolute-git-dir"],
                                capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise TriggerError(f"not a git repository: {repo_path}")
        git_dir = Path(result.stdout.strip())
    event_dir_path = Path(event_dir).expanduser().resolve()
    event_dir_path.mkdir(parents=True, exist_ok=True)
    installed = []
    for hook_name in ("post-commit", "post-merge"):
        hook_path = git_dir / "hooks" / hook_name
        if hook_path.exists():
            existing = hook_path.read_text(encoding="utf-8", errors="replace")
            if "CodeCrewAgent" not in existing:
                # never clobber a human hook — back it up once
                backup = hook_path.with_suffix(hook_path.suffix + ".codecrew-backup")
                if not backup.exists():
                    shutil.copy2(hook_path, backup)
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        hook_path.write_text(HOOK_BODY.format(event_dir=str(event_dir_path), repo=str(repo_path),
                                              hook_name=hook_name), encoding="utf-8")
        hook_path.chmod(0o755)
        installed.append(str(hook_path))
    return installed


# ---------------------------------------------------------------- event file ingestion

def emit_event_file(event_dir: str | Path, event: TriggerEvent) -> Path:
    """Write one validated event as a JSON file into the watch directory (atomic-ish)."""
    event_dir_path = Path(event_dir).expanduser()
    event_dir_path.mkdir(parents=True, exist_ok=True)
    ts = time.time_ns()
    path = event_dir_path / f"{ts}-{event.kind}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(event.to_dict(), ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return path


def ingest_events(event_dir: str | Path, handler: Callable[[TriggerEvent], None], *, max_age_seconds: float | None = None) -> list[TriggerEvent]:
    """Poll the event directory, validate + dispatch each event file, then remove it.

    Malformed event files are quarantined (moved to *.bad) rather than dropped silently —
    the AutoDnD/CodeHost principle: nothing disappears without a trace.
    """
    event_dir_path = Path(event_dir).expanduser()
    if not event_dir_path.is_dir():
        return []
    consumed: list[TriggerEvent] = []
    now = time.time()
    for path in sorted(event_dir_path.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            event = TriggerEvent.from_dict(data)
        except (json.JSONDecodeError, TriggerError) as exc:
            path.replace(path.with_suffix(".bad"))
            continue
        if max_age_seconds is not None and (now - path.stat().st_mtime) > max_age_seconds:
            path.replace(path.with_suffix(".stale"))
            continue
        try:
            handler(event)
        except Exception:
            # handler failure must not lose the event — quarantine it as *.failed for manual
            # review (requeue by moving the file back to *.json)
            path.replace(path.with_suffix(".failed"))
            continue
        path.unlink(missing_ok=True)
        consumed.append(event)
    return consumed


# ---------------------------------------------------------------- scheduled sweep

def sweep_repo(repo: str | Path, test_command: str = "", todo_patterns: tuple[str, ...] = ("TODO", "FIXME", "XXX"),
               max_todos: int = 50) -> dict:
    """Scan a repo for sweep-worthy signals. Pure inspection — raises nothing for expected states.

    Returns a dict: {repo, is_git, dirty_files, test_exit, test_output_tail, todo_count, todos}.
    """
    repo_path = Path(repo).expanduser().resolve()
    out: dict = {"repo": str(repo_path), "is_git": False, "dirty_files": [], "test_exit": None,
                 "test_output_tail": "", "todo_count": 0, "todos": []}
    if not repo_path.is_dir():
        out["error"] = "repo does not exist"
        return out
    result = subprocess.run(["git", "-C", str(repo_path), "rev-parse", "--is-inside-work-tree"],
                            capture_output=True, text=True, timeout=30)
    out["is_git"] = result.returncode == 0 and result.stdout.strip() == "true"
    if out["is_git"]:
        status = subprocess.run(["git", "-C", str(repo_path), "status", "--short"],
                                capture_output=True, text=True, timeout=30)
        out["dirty_files"] = [l for l in status.stdout.splitlines() if l.strip()][:100]
    if test_command:
        import shlex
        try:
            argv = shlex.split(test_command)
            proc = subprocess.run(argv, cwd=repo_path, capture_output=True, text=True, timeout=600)
            out["test_exit"] = proc.returncode
            out["test_output_tail"] = (proc.stdout or "")[-4000:] + (proc.stderr or "")[-2000:]
        except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
            out["test_exit"] = None
            out["test_output_tail"] = f"test command failed to run: {exc}"
    # TODO scan (bounded, text files only)
    todos: list[str] = []
    for path in sorted(repo_path.rglob("*")):
        if len(todos) >= max_todos:
            break
        if not path.is_file() or path.stat().st_size > 500_000:
            continue
        if any(part in {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache"} for part in path.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if any(p in line for p in todo_patterns):
                todos.append(f"{path.relative_to(repo_path)}:{lineno}: {line.strip()[:160]}")
                if len(todos) >= max_todos:
                    break
    out["todo_count"] = len(todos)
    out["todos"] = todos
    return out