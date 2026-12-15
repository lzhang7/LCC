"""Strict schemas for director actions, worker results, and review verdicts.

The director is the ONLY agent allowed to decide what happens next. It expresses that
decision as a single JSON action per loop iteration; the harness (orchestrator) validates
every action against these schemas before executing it. Malformed model output raises
SchemaError — unparseable output becomes an explicit parse_error transcript entry, never
a fabricated success (AutoDnD pattern).

Action vocabulary (the director's toolbelt):
  delegate    — send one focused job to a worker role (implementer/test_writer/reviewer/fixer)
  fan_out     — send N jobs to workers in parallel (same-model parallelism is ~free on LM Studio)
  run_tests   — execute the project's test command in the worktree (ground truth, not a claim)
  read_file   — read a repo file (scoped; traversal rejected)
  list_dir    — list a repo directory
  done        — finish with a structured report
  escalate    — stop and hand to a human with a reason
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VALID_ACTIONS = {"delegate", "fan_out", "run_tests", "read_file", "list_dir", "done", "escalate"}
WORKER_ROLES = ("implementer", "test_writer", "reviewer", "fixer")
VALID_VERDICTS = {"pass", "needs_fixes", "reject"}


class SchemaError(ValueError):
    """Raised when a structured model output fails validation."""


def _str_list(value: Any, where: str, *, allow_empty: bool = True) -> list[str]:
    if not isinstance(value, list):
        raise SchemaError(f"{where} must be a list of strings, got {type(value).__name__}")
    out = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise SchemaError(f"{where} must contain only non-empty strings, got {item!r}")
        out.append(item.strip())
    if not allow_empty and not out:
        raise SchemaError(f"{where} must not be empty")
    return out


def _str_dict(value: Any, where: str) -> dict[str, str]:
    """Validate a {path: content} mapping. Keys must be non-empty strings; values must be strings."""
    if not isinstance(value, dict):
        raise SchemaError(f"{where} must be an object mapping path -> content, got {type(value).__name__}")
    out: dict[str, str] = {}
    for k, v in value.items():
        if not isinstance(k, str) or not k.strip():
            raise SchemaError(f"{where} keys must be non-empty strings, got {k!r}")
        if not isinstance(v, str):
            raise SchemaError(f"{where}[{k!r}] must be a string (file content), got {type(v).__name__}")
        out[k.strip()] = v
    return out


@dataclass(frozen=True)
class Delegation:
    """One focused job for one worker role."""
    role: str
    instruction: str
    context: str = ""

    @classmethod
    def from_dict(cls, data: Any, where: str = "delegation") -> "Delegation":
        if not isinstance(data, dict):
            raise SchemaError(f"{where} must be an object, got {type(data).__name__}")
        role = data.get("role")
        if not isinstance(role, str) or role.strip() not in WORKER_ROLES:
            raise SchemaError(f"{where}.role must be one of {WORKER_ROLES}, got {role!r}")
        instruction = data.get("instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            raise SchemaError(f"{where}.instruction must be a non-empty string, got {instruction!r}")
        context = data.get("context", "")
        if not isinstance(context, str):
            raise SchemaError(f"{where}.context must be a string, got {type(context).__name__}")
        return cls(role=role.strip(), instruction=instruction.strip(), context=context.strip())


@dataclass(frozen=True)
class DirectorAction:
    """One validated action from the director's action loop."""
    action: str
    delegations: list[Delegation] = field(default_factory=list)
    command: str = ""          # run_tests
    path: str = ""             # read_file / list_dir
    summary: str = ""          # done
    files_changed: list[str] = field(default_factory=list)  # done
    risks: list[str] = field(default_factory=list)          # done
    reason: str = ""           # escalate

    @classmethod
    def from_dict(cls, data: Any) -> "DirectorAction":
        if not isinstance(data, dict):
            raise SchemaError(f"director action must be an object, got {type(data).__name__}")
        action = data.get("action")
        if not isinstance(action, str) or action.strip() not in VALID_ACTIONS:
            raise SchemaError(f"director action must be one of {sorted(VALID_ACTIONS)}, got {action!r}")
        action = action.strip()

        delegations: list[Delegation] = []
        if action == "delegate":
            delegations.append(Delegation.from_dict(data))
        elif action == "fan_out":
            raw = data.get("delegations")
            if not isinstance(raw, list) or not raw:
                raise SchemaError("fan_out requires a non-empty 'delegations' list")
            if len(raw) > 8:
                raise SchemaError(f"fan_out is capped at 8 parallel delegations, got {len(raw)}")
            delegations = [Delegation.from_dict(d, f"fan_out.delegations[{i}]") for i, d in enumerate(raw)]

        command = ""
        if action == "run_tests":
            command = data.get("command")
            if not isinstance(command, str) or not command.strip():
                raise SchemaError("run_tests requires a non-empty 'command' string")
            command = command.strip()

        path = ""
        if action in ("read_file", "list_dir"):
            path = data.get("path", ".")
            if not isinstance(path, str) or not path.strip():
                raise SchemaError(f"{action} requires a 'path' string")
            path = path.strip()

        summary = ""
        files_changed: list[str] = []
        risks: list[str] = []
        if action == "done":
            summary = data.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                raise SchemaError("done requires a non-empty 'summary' string")
            summary = summary.strip()
            files_changed = _str_list(data.get("files_changed", []), "done.files_changed")
            risks = _str_list(data.get("risks", []), "done.risks")

        reason = ""
        if action == "escalate":
            reason = data.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise SchemaError("escalate requires a non-empty 'reason' string")
            reason = reason.strip()

        return cls(action=action, delegations=delegations, command=command, path=path,
                   summary=summary, files_changed=files_changed, risks=risks, reason=reason)

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "delegations": [{"role": d.role, "instruction": d.instruction, "context": d.context} for d in self.delegations],
            "command": self.command,
            "path": self.path,
            "summary": self.summary,
            "files_changed": list(self.files_changed),
            "risks": list(self.risks),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class WorkerResult:
    """Structured result every file-producing worker must emit.

    The live E2E run (2026-12-08) proved workers cannot *claim* files — they must
    carry contents: `files` maps relative path -> full file content, and the
    orchestrator writes them into the task worktree. files_changed is then derived
    from what was actually written (grounded, not claimed).
    """
    role: str = ""
    files: dict[str, str] = field(default_factory=dict)
    files_changed: list[str] = field(default_factory=list)
    summary: str = ""
    notes: str = ""

    @classmethod
    def from_dict(cls, data: Any, role: str = "") -> "WorkerResult":
        if not isinstance(data, dict):
            raise SchemaError(f"worker result must be an object, got {type(data).__name__}")
        summary = data.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            raise SchemaError(f"worker result summary must be a non-empty string, got {summary!r}")
        notes = data.get("notes", "")
        if not isinstance(notes, str):
            raise SchemaError(f"worker result notes must be a string, got {type(notes).__name__}")
        files = _str_dict(data.get("files", {}), "worker result files")
        return cls(
            role=role,
            files=files,
            files_changed=sorted(files.keys()) or _str_list(data.get("files_changed", []), "worker result files_changed"),
            summary=summary.strip(),
            notes=notes.strip(),
        )

    def to_dict(self) -> dict:
        return {"role": self.role, "files_changed": list(self.files_changed), "summary": self.summary, "notes": self.notes}


@dataclass(frozen=True)
class ReviewVerdict:
    """Reviewer verdict. 'pass' cannot carry issues; 'needs_fixes' must list one; 'reject' needs a reason."""
    verdict: str
    issues: list[str] = field(default_factory=list)
    reason: str = ""
    quotes: list[str] = field(default_factory=list)  # lines quoted from the diff supporting each issue

    @classmethod
    def from_dict(cls, data: Any) -> "ReviewVerdict":
        if not isinstance(data, dict):
            raise SchemaError(f"review verdict must be an object, got {type(data).__name__}")
        verdict = data.get("verdict")
        if verdict not in VALID_VERDICTS:
            raise SchemaError(f"verdict must be one of {sorted(VALID_VERDICTS)}, got {verdict!r}")
        issues = _str_list(data.get("issues", []), "review verdict issues")
        quotes = _str_list(data.get("quotes", []), "review verdict quotes")
        reason = data.get("reason", "")
        if not isinstance(reason, str):
            raise SchemaError(f"review verdict reason must be a string, got {type(reason).__name__}")
        reason = reason.strip()
        if verdict == "pass" and issues:
            raise SchemaError("a 'pass' verdict cannot carry issues — use needs_fixes instead")
        if verdict == "needs_fixes" and not issues:
            raise SchemaError("a 'needs_fixes' verdict must list at least one issue")
        if verdict == "reject" and not reason:
            raise SchemaError("a 'reject' verdict must carry a non-empty reason")
        return cls(verdict=verdict, issues=issues, reason=reason, quotes=quotes)

    def to_dict(self) -> dict:
        return {"verdict": self.verdict, "issues": list(self.issues), "reason": self.reason, "quotes": list(self.quotes)}


@dataclass(frozen=True)
class Plan:
    """Optional director plan artifact (schema-validated like CodeHost's)."""
    steps: list[str]
    expected_files: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: Any) -> "Plan":
        if not isinstance(data, dict):
            raise SchemaError(f"plan must be an object, got {type(data).__name__}")
        return cls(
            steps=_str_list(data.get("steps"), "plan.steps", allow_empty=False),
            expected_files=_str_list(data.get("expected_files", []), "plan.expected_files"),
            acceptance_criteria=_str_list(data.get("acceptance_criteria", []), "plan.acceptance_criteria"),
            risks=_str_list(data.get("risks", []), "plan.risks"),
        )

    def to_dict(self) -> dict:
        return {
            "steps": list(self.steps),
            "expected_files": list(self.expected_files),
            "acceptance_criteria": list(self.acceptance_criteria),
            "risks": list(self.risks),
        }


def parse_json_object(text: str) -> dict:
    """Extract one JSON object from model output, tolerating code fences and preamble.

    Raises SchemaError if no valid JSON object can be found — callers record a parse_error.
    """
    if not isinstance(text, str) or not text.strip():
        raise SchemaError("empty model output — cannot parse JSON object")
    stripped = text.strip()
    # strip a surrounding code fence if present
    if stripped.startswith("```"):
        stripped = stripped.strip("`")
        if stripped.lower().startswith("json"):
            stripped = stripped[4:]
        stripped = stripped.strip()
    # fast path
    import json as _json
    try:
        data = _json.loads(stripped)
        if isinstance(data, dict):
            return data
        raise SchemaError(f"parsed JSON is not an object: {type(data).__name__}")
    except _json.JSONDecodeError:
        pass
    # scan for the first balanced {...} block
    depth = 0
    start = -1
    for i, ch in enumerate(stripped):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                candidate = stripped[start : i + 1]
                try:
                    data = _json.loads(candidate)
                except _json.JSONDecodeError:
                    start = -1
                    continue
                if isinstance(data, dict):
                    return data
                raise SchemaError(f"parsed JSON is not an object: {type(data).__name__}")
    raise SchemaError(f"no valid JSON object found in model output (first 200 chars: {stripped[:200]!r})")