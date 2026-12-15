"""Append-only JSONL transcript per task (§5) — the audit trail you can read after the fact.

Every stage transition, model call summary, verdict, parse_error, test result, resource
decision, and learning adjustment lands here as a validated entry. Nothing unvalidated ever
reaches the file; unparseable model output is recorded as an explicit `parse_error` entry.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_TYPES = {
    "task_created",
    "stage_transition",
    "model_call",
    "verdict",
    "parse_error",
    "test_result",
    "resource_decision",
    "learning_adjustment",
    "report",
    "tool_action",   # worker action executed through the tool layer (Phase 2)
    "git_diff",      # worktree diff/status snapshot before cleanup (Phase 2)
    "grounding_lint",  # mechanical existence check on claimed files (Phase 3)
}


class TranscriptError(ValueError):
    """Raised when a transcript entry is invalid or the file cannot be read."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class TranscriptEntry:
    type: str
    content: str
    task_id: str
    stage: str = ""
    timestamp: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.type not in VALID_TYPES:
            raise TranscriptError(f"type must be one of {sorted(VALID_TYPES)}, got {self.type!r}")
        if not isinstance(self.content, str) or not self.content.strip():
            raise TranscriptError("content must be a non-empty string")
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise TranscriptError(f"task_id must be a non-empty string, got {self.task_id!r}")
        if not isinstance(self.stage, str):
            raise TranscriptError(f"stage must be a string, got {type(self.stage).__name__}")
        if not isinstance(self.data, dict):
            raise TranscriptError(f"data must be an object, got {type(self.data).__name__}")
        self.content = self.content.strip()
        if not self.timestamp:
            self.timestamp = _now_iso()

    @classmethod
    def from_dict(cls, data: Any) -> "TranscriptEntry":
        if not isinstance(data, dict):
            raise TranscriptError(f"transcript entry must be an object, got {type(data).__name__}")
        return cls(
            type=data.get("type"),
            content=data.get("content"),
            task_id=data.get("task_id"),
            stage=data.get("stage", "") or "",
            timestamp=data.get("timestamp", "") or "",
            data=data.get("data", {}) or {},
        )

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "content": self.content,
            "task_id": self.task_id,
            "stage": self.stage,
            "timestamp": self.timestamp,
            "data": dict(self.data),
        }


def load(path: str | Path) -> list[TranscriptEntry]:
    path = Path(path)
    if not path.exists():
        return []
    entries: list[TranscriptEntry] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise TranscriptError(f"transcript line {lineno} is not valid JSON ({path}): {exc}") from exc
        try:
            entries.append(TranscriptEntry.from_dict(raw))
        except TranscriptError as exc:
            raise TranscriptError(f"transcript line {lineno} is invalid ({path}): {exc}") from exc
    return entries


def append(path: str | Path, entry: TranscriptEntry) -> None:
    """Validate and append one entry as a single JSONL line (created if missing)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry.to_dict()) + "\n")
