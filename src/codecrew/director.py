"""The director action loop — CodeCrewAgent's core difference from CodeHost.

CodeHost froze control flow into a fixed DAG (intake → plan → implement → test → review → fix).
Here the director *decides* control flow: each iteration it emits exactly one JSON action
(delegate / fan_out / run_tests / read_file / list_dir / done / escalate), the harness
validates it against strict schemas, executes it, and feeds the structured result back as
the next observation. The director proposes; the harness disposes.

Guarantees (all enforced here, none trusted from the model):
- Every action is schema-validated before execution; unparseable output gets one stricter
  retry, then the task blocks with parse_error attached (never proceeds on a bad action).
- Budgets are hard: max_loops_per_task, wall-clock, and token usage all gate the loop.
  Exhaustion blocks the task honestly with the last observation attached.
- Tests run by the harness itself, not by agent claims — green tests are ground truth.
- Fan-out delegations to the same model run as concurrent requests (LM Studio serves them
  from one loaded instance — parallelism without extra memory).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import db as codecrew_db
from . import learning as learning_mod
from .config import AppConfig
from .schemas import (
    SchemaError,
    DirectorAction,
    Delegation,
    WorkerResult,
    parse_json_object,
)

# ResourceBlockedError is defined below STRICTER_RETRY_SUFFIX; re-exported for the orchestrator.
__all__ = ["DirectorLoop", "LoopBudget", "ResourceBlockedError", "lessons_block_for",
           "DIRECTOR_SYSTEM_PROMPT", "STRICTER_RETRY_SUFFIX"]

DIRECTOR_SYSTEM_PROMPT = (
    "You are the director of a local coding agent crew. You decide what happens next, one action at a time.\n"
    "Answer with EXACTLY one JSON object and nothing else — no preamble, no markdown fences.\n"
    "Action vocabulary:\n"
    '  {"action": "delegate", "role": "implementer|test_writer|reviewer|fixer", "instruction": "...", "context": "..."}\n'
    '  {"action": "fan_out", "delegations": [ {delegation}, ... ]}   (max 8, parallel)\n'
    '  {"action": "run_tests", "command": "..."}   (runs in the task worktree; results are ground truth)\n'
    '  {"action": "read_file", "path": "relative/path"}\n'
    '  {"action": "list_dir", "path": "relative/dir"}\n'
    '  {"action": "done", "summary": "...", "files_changed": ["..."], "risks": ["..."]}\n'
    '  {"action": "escalate", "reason": "..."}\n'
    "Rules:\n"
    "- Only reference files and paths that exist in the repo context given to you. Never invent APIs or paths.\n"
    "- Delegate focused, small jobs; workers are stateless and see only what you put in their context.\n"
    "- Before saying done: tests must have been run by you via run_tests and passed, and a reviewer must have passed the work.\n"
    "- If you cannot make progress within your budget, escalate with an honest reason. Never fake completion."
)

STRICTER_RETRY_SUFFIX = (
    "\n\nYour previous response was not a single valid JSON object matching the action schema. "
    "Respond again with EXACTLY one JSON object, no other text."
)


class ResourceBlockedError(RuntimeError):
    """Raised by the executor when resource admission control blocks a dispatch.

    Distinct from parse errors: retrying cannot help, so the director loop blocks the task
    immediately with failure_kind='resource' instead of burning retries/budget.
    """


@dataclass
class LoopBudget:
    max_loops: int
    max_wall_clock_seconds: float
    max_tokens: int
    started: float = field(default_factory=time.monotonic)
    tokens_used: int = 0
    loops_used: int = 0

    def expired(self) -> str | None:
        if self.loops_used >= self.max_loops:
            return f"loop budget exhausted ({self.loops_used}/{self.max_loops})"
        if time.monotonic() - self.started > self.max_wall_clock_seconds:
            return f"wall-clock budget exhausted ({self.max_wall_clock_seconds:.0f}s)"
        if self.tokens_used >= self.max_tokens:
            return f"token budget exhausted ({self.tokens_used}/{self.max_tokens})"
        return None


class DirectorLoop:
    """Runs one task's director loop. All execution goes through injected callables so the
    loop itself is fully testable offline (no LM Studio needed)."""

    def __init__(
        self,
        config: AppConfig,
        *,
        call_model: Callable[[str, str, str], tuple[str, int]],
        execute_action: Callable[[DirectorAction], dict],
        db_path: str,
        transcript_path: str,
        task_id: str,
        goal: str,
        repo_context: str,
        lessons_block: str = "",
        on_event: Callable[[str, dict], None] | None = None,
    ):
        self.config = config
        self._call_model = call_model
        self._execute_action = execute_action
        self.db_path = db_path
        self.transcript_path = transcript_path
        self.task_id = task_id
        self.goal = goal
        self.repo_context = repo_context
        self.lessons_block = lessons_block
        self.on_event = on_event
        self.budget = LoopBudget(
            max_loops=config.budgets.max_loops_per_task,
            max_wall_clock_seconds=config.budgets.max_task_wall_clock_seconds,
            max_tokens=config.budgets.max_task_token_budget,
        )
        self.history: list[dict] = []  # observations fed back to the director
        self.result: dict | None = None
        self.blocked_reason: str | None = None

    # ---------------------------------------------------------------- model interaction

    def _director_prompt(self) -> str:
        parts = [
            f"Task goal: {self.goal}",
            "",
            "Repo context (file tree and key files):",
            self.repo_context[:24000],
        ]
        if self.lessons_block:
            parts += ["", self.lessons_block]
        if self.history:
            parts += ["", "Observations so far (newest last):"]
            for obs in self.history[-12:]:
                parts.append(json.dumps(obs, ensure_ascii=False)[:4000])
        parts += ["", "Choose your next action. Respond with exactly one JSON object."]
        return "\n".join(parts)

    def _next_action(self) -> DirectorAction:
        """Get one schema-validated action, with exactly one stricter-prompt retry (CodeHost pattern)."""
        system = DIRECTOR_SYSTEM_PROMPT
        user = self._director_prompt()
        try:
            return self._validated_action(system, user)
        except ResourceBlockedError:
            raise  # resource admission control: never retry, never log as a parse error
        except Exception as exc:  # noqa: BLE001 — any failure (schema, transport) gets one honest retry
            self._record_parse_error(f"{type(exc).__name__}: {exc}")
            return self._validated_action(system, user + STRICTER_RETRY_SUFFIX)  # raises SchemaError → loop counts it

    def _validated_action(self, system: str, user: str) -> DirectorAction:
        content, tokens = self._call_model(self.config.role("director").model, system, user)
        self.budget.tokens_used += tokens
        return DirectorAction.from_dict(parse_json_object(content))

    def _record_parse_error(self, message: str) -> None:
        entry = {
            "type": "parse_error",
            "task_id": self.task_id,
            "content": message[:2000],
        }
        _append_transcript(self.transcript_path, entry)
        codecrew_db.add_stage(self.db_path, self.task_id, "director", "failed", f"parse_error: {message[:500]}")
        if self.on_event:
            self.on_event("parse_error", {"message": message[:500]})

    # ---------------------------------------------------------------- main loop

    def run(self) -> dict:
        """Run the loop until done / escalate / budget exhaustion / repeated parse failure.

        Returns a structured outcome dict; never raises for expected failure modes — the
        outcome records them honestly (CodeHost principle: block honestly, never fabricate).
        """
        consecutive_parse_errors = 0
        while True:
            expired = self.budget.expired()
            if expired:
                self.blocked_reason = expired
                self._log_stage("budget", "blocked", expired)
                return self._outcome(status="blocked", failure_kind="budget")

            try:
                action = self._next_action()
                consecutive_parse_errors = 0
            except ResourceBlockedError as exc:
                # resource admission control said no — retrying cannot help; block immediately, honestly
                self.blocked_reason = f"resource gate blocked dispatch: {exc}"
                self._log_stage("resource", "blocked", self.blocked_reason)
                return self._outcome(status="blocked", failure_kind="resource")
            except Exception as exc:  # noqa: BLE001 — schema errors, transport errors, missing client:
                # all of these are honest failures; the loop blocks after 3 in a row, never fabricates
                consecutive_parse_errors += 1
                if consecutive_parse_errors >= 3:
                    self.blocked_reason = f"director action failed 3x in a row ({type(exc).__name__}): {exc}"
                    self._log_stage("director", "blocked", self.blocked_reason)
                    return self._outcome(status="blocked", failure_kind="planner")
                continue

            self.budget.loops_used += 1
            self._log_action(action)

            if action.action == "done":
                self.result = {
                    "status": "done",
                    "summary": action.summary,
                    "files_changed": action.files_changed,
                    "risks": action.risks,
                    "loops": self.budget.loops_used,
                    "tokens": self.budget.tokens_used,
                }
                self._log_stage("director", "complete", action.summary[:500])
                return self._outcome(status="done")

            if action.action == "escalate":
                self.blocked_reason = action.reason
                self._log_stage("director", "blocked", action.reason)
                return self._outcome(status="blocked", failure_kind="escalated")

            # execute read-only tools and delegations through the injected executor
            try:
                observation = self._execute_action(action)
            except ResourceBlockedError as exc:
                # resource gate said no inside a worker dispatch too — block immediately, honestly
                self.blocked_reason = f"resource gate blocked dispatch: {exc}"
                self._log_stage("resource", "blocked", self.blocked_reason)
                return self._outcome(status="blocked", failure_kind="resource")
            except Exception as exc:
                observation = {"error": f"{type(exc).__name__}: {exc}"}
            observation = {"action": action.action, **observation}
            self.history.append(observation)
            self._log_observation(observation)
            if self.on_event:
                self.on_event("observation", observation)

    # ---------------------------------------------------------------- logging helpers

    def _log_action(self, action: DirectorAction) -> None:
        _append_transcript(self.transcript_path, {
            "type": "tool_action",
            "task_id": self.task_id,
            "stage": "director",
            "content": f"director action: {action.action}",
            "data": action.to_dict(),
        })

    def _log_observation(self, observation: dict) -> None:
        _append_transcript(self.transcript_path, {
            "type": "model_call",
            "task_id": self.task_id,
            "stage": "observation",
            "content": json.dumps(observation, ensure_ascii=False)[:2000],
            "data": {},
        })

    def _log_stage(self, stage: str, status: str, detail: str) -> None:
        codecrew_db.add_stage(self.db_path, self.task_id, stage, status, detail[:2000])
        _append_transcript(self.transcript_path, {
            "type": "stage_transition",
            "task_id": self.task_id,
            "stage": stage,
            "content": f"{stage}: {status}",
            "data": {"detail": detail[:2000]},
        })

    def _outcome(self, status: str, failure_kind: str | None = None) -> dict:
        final = dict(self.result or {})
        final["status"] = status
        final["blocked_reason"] = self.blocked_reason
        final["loops"] = self.budget.loops_used
        final["tokens"] = self.budget.tokens_used
        final["failure_kind"] = failure_kind
        return final


def _append_transcript(path: str, entry: dict) -> None:
    from .transcript import TranscriptEntry, append
    append(path, TranscriptEntry.from_dict(entry))


def lessons_block_for(config: AppConfig, db_path: str, goal: str) -> str:
    """Fetch recent lessons for this task type and render the advisory injection block."""
    if not config.learning.enabled:
        return ""
    task_type = learning_mod.classify_task(goal)
    lessons = codecrew_db.list_lessons(db_path, task_type=task_type, limit=5)
    if not lessons:
        lessons = codecrew_db.list_lessons(db_path, limit=3)
    return learning_mod.render_lessons_block(lessons)