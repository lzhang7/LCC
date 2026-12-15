"""Grounding lint (§4, §8) — mechanical existence check on claimed file paths.

Agents claim files they changed; the Flow verifies those claims against the worktree before
the reviewer sees them. A claimed path that escapes the repo or does not exist is a hard
grounding failure — it is logged to the transcript and can force a needs_fixes verdict even
if the model says pass. This is deliberately mechanical (no LLM judgment): existence of a
path is checkable, intent is not.
"""
from __future__ import annotations

from pathlib import Path

from .tools import ToolError, resolve_in_repo


def grounding_lint(repo: str | Path, paths: list[str]) -> dict:
    """Check that each claimed path exists inside the repo. Returns a structured result.

    {"checked": int, "missing": [path, ...]} — missing entries are reported as given (repo-relative).
    Paths that escape the repo root count as missing (they cannot be real claims).
    """
    checked = 0
    missing: list[str] = []
    for raw in paths or []:
        if not isinstance(raw, str) or not raw.strip():
            continue
        rel = raw.strip()
        checked += 1
        try:
            candidate = resolve_in_repo(repo, rel)
        except ToolError:
            missing.append(rel)
            continue
        if not candidate.exists():
            missing.append(rel)
    return {"checked": checked, "missing": missing}
