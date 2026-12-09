"""Orchestrator — the service side of CodeCrewAgent.

Owns everything the director must NOT own:
- the task queue (SQLite) and its lifecycle (pending → running → complete/failed/blocked)
- resource admission control before every model dispatch (CodeHost §7, carried over)
- the daily budget governor (tokens + wall clock across all tasks)
- per-repo autonomy tiers (observe / suggest / act_on_branch / act_and_merge)
- trigger consumption (git hooks, file-watch events, scheduled sweeps)
- worktree isolation per task; nothing touches the main branch without an approval

The director loop itself lives in director.py; this module supplies the executor callbacks
it calls (read_file, list_dir, run_tests, delegate, fan_out) and records outcomes + lessons.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import db as codecrew_db
from . import learning as learning_mod
from . import resource as resource_mod
from . import tools as tool_layer
from . import worktree as wt
from .config import AppConfig, ConfigError
from .director import DirectorLoop, ResourceBlockedError, lessons_block_for
from .schemas import SchemaError, DirectorAction, WorkerResult, ReviewVerdict


class OrchestratorError(RuntimeError):
    pass


def _today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


@dataclass
class TaskOutcome:
    task_id: str
    status: str            # complete | failed | blocked
    failure_kind: str | None
    detail: str
    loops: int = 0
    tokens: int = 0


class Orchestrator:
    def __init__(
        self,
        config: AppConfig,
        db_path: str | Path,
        transcript_dir: str | Path,
        *,
        call_model: Callable[[str, str, str], tuple[str, int]] | None = None,
        resource_gate: Callable[[str, int], resource_mod.AdmissionDecision] | None = None,
        max_fan_out: int = 4,
    ):
        self.config = config
        self.db_path = Path(db_path)
        self.transcript_dir = Path(transcript_dir)
        self._call_model = call_model  # (model, system, user) -> (content, tokens_used)
        self._resource_gate = resource_gate or self._default_resource_gate
        self.max_fan_out = max_fan_out
        codecrew_db.init_db(self.db_path)
        self.transcript_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- budget governor

    def check_budget(self) -> tuple[bool, str]:
        """Daily token + wall-clock governor. Returns (allowed, reason). Exhausted budget blocks new tasks."""
        usage = codecrew_db.get_usage(self.db_path, _today_utc())
        if int(usage.get("tokens", 0)) >= self.config.budgets.daily_token_budget:
            return False, f"daily token budget exhausted ({usage['tokens']}/{self.config.budgets.daily_token_budget})"
        if float(usage.get("wall_clock_seconds", 0)) >= self.config.budgets.daily_wall_clock_seconds:
            return False, f"daily wall-clock budget exhausted ({usage['wall_clock_seconds']:.0f}s)"
        return True, ""

    def record_budget(self, tokens: int, wall_clock_seconds: float) -> None:
        codecrew_db.record_usage(self.db_path, _today_utc(), tokens=tokens, wall_clock_seconds=wall_clock_seconds)

    # ---------------------------------------------------------------- resource gate

    def _default_resource_gate(self, model: str, context_length: int) -> resource_mod.AdmissionDecision:
        try:
            snapshot = resource_mod.collect_memory()
            models = resource_mod.fetch_models()
        except resource_mod.ResourceError as exc:
            # inspection failed — allow but record honestly; the machine is the ultimate arbiter
            return resource_mod.AdmissionDecision(
                allowed=True, reasons=[f"resource inspection failed ({exc}); dispatching without gate"],
                ceiling_gb=self.config.resource.hard_memory_ceiling_gb,
            )
        resident = [m for m in models if m.is_loaded]
        # check_admission's contract: resident_models must also include the requested model when it
        # is not yet loaded, so its catalog size + KV estimate count toward the ceiling. Without this
        # the gate undercounts exactly when a new model would be loaded (the riskiest moment).
        target = next((m for m in models if m.key == model), None)
        if target is not None and not target.is_loaded:
            resident.append(resource_mod.ModelInfo(key=model, size_bytes=target.size_bytes, loaded_instances=[]))
        return resource_mod.check_admission(
            snapshot=snapshot,
            resident_models=resident,
            requested_model=model,
            context_length=context_length,
            ceiling_gb=self.config.resource.hard_memory_ceiling_gb,
            max_loaded=self.config.resource.max_loaded_models,
            kv_bytes_per_token=self.config.resource.kv_bytes_per_token,
            swap_tolerance_mb=self.config.resource.swap_used_tolerance_mb,
        )

    # ---------------------------------------------------------------- task lifecycle

    def submit(self, goal: str, repo_path: str, constraints: str = "", source: str = "human") -> dict:
        """Intake: validate, check budgets + resource gate, create the task record."""
        allowed, reason = self.check_budget()
        if not allowed:
            raise OrchestratorError(f"budget governor blocked intake: {reason}")
        repo = Path(repo_path).expanduser()
        if not repo.is_dir():
            raise OrchestratorError(f"target repo does not exist: {repo}")
        tier = codecrew_db.get_repo_tier(self.db_path, str(repo))["tier"]
        if tier == "observe":
            codecrew_db.add_event(self.db_path, "manual", str(repo), {"goal": goal, "note": "observe tier: logged only"})
            raise OrchestratorError(f"repo {repo} is in observe tier — task logged as an event, not run")
        task = codecrew_db.create_task(
            self.db_path, goal=goal, repo_path=str(repo), constraints=constraints,
            task_type=learning_mod.classify_task(goal), source=source,
        )
        return task

    def run_task(self, task_id: str) -> TaskOutcome:
        """Run one task through the director loop. Serializes per task; budgets recorded after."""
        codecrew_db.get_task(self.db_path, task_id)  # raises DatabaseError if unknown
        codecrew_db.update_task_status(self.db_path, task_id, "running")
        try:
            return self._run_task_inner(task_id)
        except Exception:
            # unexpected failure — never leave a task stuck in "running" forever (always-on safety)
            try:
                codecrew_db.update_task_status(self.db_path, task_id, "failed")
            except Exception:
                pass  # bookkeeping failure must not mask the original error
            raise

    def _run_task_inner(self, task_id: str) -> TaskOutcome:
        task = codecrew_db.get_task(self.db_path, task_id)
        repo = Path(task["repo_path"])
        transcript_path = self.transcript_dir / f"{task_id}.jsonl"
        started = time.monotonic()
        fix_iterations = 0
        failure_kind: str | None = None
        final_status = "failed"
        detail = ""

        worktree: Path | None = None
        try:
            worktree = wt.create_worktree(repo, task_id)
        except wt.WorktreeError as exc:
            final_status, failure_kind, detail = "blocked", "worktree", str(exc)
            return self._finalize(task_id, final_status, failure_kind, detail, 0, 0)

        def on_event(kind: str, payload: dict) -> None:
            pass  # hook point for SSE/UI streaming later

        lessons = lessons_block_for(self.config, self.db_path, task["goal"])

        def call_model(model: str, system: str, user: str) -> tuple[str, int]:
            if self._call_model is None:
                raise OrchestratorError("no model client configured — refusing to fabricate output")
            try:
                ctx_len = self.config.role_for_model(model).context_length
            except ConfigError:
                ctx_len = self.config.role("director").context_length
            decision = self._resource_gate(model, ctx_len)
            _append(self.transcript_dir / f"{task_id}.jsonl", "resource_decision",
                    f"admission for {model}: {'allowed' if decision.allowed else 'BLOCKED'}", decision.to_dict())
            if not decision.allowed:
                # ResourceBlockedError (not OrchestratorError): the director loop blocks the task
                # immediately with failure_kind='resource' instead of burning retries.
                raise ResourceBlockedError(f"{'; '.join(decision.reasons)}")
            return self._call_model(model, system, user)

        loop = DirectorLoop(
            self.config,
            call_model=call_model,
            execute_action=lambda action: self._execute(action, worktree, task_id, call_model),
            db_path=str(self.db_path),
            transcript_path=str(transcript_path),
            task_id=task_id,
            goal=task["goal"],
            repo_context=self._repo_context(worktree),
            lessons_block=lessons,
            on_event=on_event,
        )
        outcome = loop.run()
        elapsed = time.monotonic() - started
        self.record_budget(outcome.get("tokens", 0), elapsed)

        if outcome["status"] == "done":
            # grounding lint on claimed files — mechanical, always (CodeHost Phase 3)
            lint = _grounding(worktree, outcome.get("files_changed", []))
            _append(transcript_path, "grounding_lint",
                    f"checked {lint['checked']} claimed file(s), {len(lint['missing'])} missing", lint)
            if lint["missing"]:
                final_status, failure_kind = "blocked", "grounding"
                detail = f"reviewer/director claimed nonexistent files: {lint['missing']}"
            else:
                final_status, detail = "complete", outcome.get("summary", "")
        else:
            final_status = "blocked" if outcome["status"] == "blocked" else "failed"
            failure_kind = outcome.get("failure_kind")
            detail = outcome.get("blocked_reason") or ""

        return self._finalize(task_id, final_status, failure_kind, detail,
                              outcome.get("loops", 0), outcome.get("tokens", 0))

    def _finalize(self, task_id: str, status: str, failure_kind: str | None, detail: str, loops: int, tokens: int) -> TaskOutcome:
        db_status = {"complete": "complete", "failed": "failed", "blocked": "blocked"}.get(status, "failed")
        codecrew_db.update_task_status(self.db_path, task_id, db_status)
        _append(self.transcript_dir / f"{task_id}.jsonl", "report", f"task {db_status}: {detail[:1000]}",
                {"failure_kind": failure_kind or "", "loops": loops, "tokens": tokens})
        if self.config.learning.enabled:
            try:
                learning_mod.finalize_task(self.db_path, task_id, db_status, failure_kind, 0, self.config)
            except Exception as exc:  # bookkeeping must never mask the real outcome
                _append(self.transcript_dir / f"{task_id}.jsonl", "learning_adjustment", f"finalize failed: {exc}", {})
        return TaskOutcome(task_id=task_id, status=db_status, failure_kind=failure_kind, detail=detail, loops=loops, tokens=tokens)

    # ---------------------------------------------------------------- action executor

    def _execute(self, action: DirectorAction, worktree: Path, task_id: str,
                   call_model=None) -> dict:
        """Execute one validated director action against the worktree. Returns an observation dict.

        `call_model` is the resource-gated callable for this task — every model dispatch
        (director or worker) goes through admission control, never around it.
        """
        repo = str(worktree)
        if action.action == "read_file":
            try:
                content = tool_layer.read_file(repo, action.path)
                return {"ok": True, "content": content[:16000]}
            except tool_layer.ToolError as exc:
                return {"ok": False, "error": str(exc)}
        if action.action == "list_dir":
            try:
                return {"ok": True, "entries": tool_layer.list_dir(repo, action.path)}
            except tool_layer.ToolError as exc:
                return {"ok": False, "error": str(exc)}
        if action.action == "run_tests":
            try:
                result = tool_layer.run_tests(repo, action.command)
                _append(self.transcript_dir / f"{task_id}.jsonl", "test_result",
                        f"exit={result['exit_code']} timed_out={result['timed_out']}",
                        {"command": result["command"]})
                return {"ok": result["exit_code"] == 0, **{k: result[k] for k in ("exit_code", "timed_out", "stdout", "stderr")}}
            except tool_layer.ToolError as exc:
                return {"ok": False, "error": str(exc)}
        if action.action in ("delegate", "fan_out"):
            return self._run_delegations(action.delegations, worktree, task_id, call_model)
        return {"ok": False, "error": f"unknown action {action.action!r}"}

    def _run_delegations(self, delegations: list, worktree: Path, task_id: str, call_model=None) -> dict:
        """Run delegations; same-model fan-out goes parallel (ThreadPoolExecutor), else sequential."""
        cm = call_model if call_model is not None else self._call_model
        if cm is None:
            raise OrchestratorError("no model client configured — refusing to fabricate output")
        results: list[dict] = []
        if len(delegations) > 1:
            with ThreadPoolExecutor(max_workers=min(len(delegations), self.max_fan_out)) as pool:
                futs = [pool.submit(self._run_one_delegation, d, worktree, task_id, cm) for d in delegations]
                results = [f.result() for f in futs]
        else:
            results = [self._run_one_delegation(delegations[0], worktree, task_id, cm)]
        return {"ok": all(r.get("ok", False) for r in results), "results": results}

    def _run_one_delegation(self, delegation, worktree: Path, task_id: str, call_model=None) -> dict:
        cm = call_model if call_model is not None else self._call_model
        if cm is None:
            raise OrchestratorError("no model client configured — refusing to fabricate output")
        role_cfg = self.config.role(delegation.role)
        system = _worker_system_prompt(delegation.role)
        user = (
            f"You are the {delegation.role} agent. Work only inside the provided repo context.\n"
            f"Instruction: {delegation.instruction}\n"
            + (f"Context:\n{delegation.context[:12000]}\n" if delegation.context else "")
            + "\nRespond with exactly one JSON object: "
              '{"files": {"relative/path": "<full file content>"}, "summary": "...", "notes": "..."}'
        )
        try:
            content, tokens = cm(role_cfg.model, system, user)
            self.record_budget(tokens, 0.0)
            result = WorkerResult.from_dict(_extract_json(content), role=delegation.role)
            written = _persist_worker_files(worktree, result)
            _append(self.transcript_dir / f"{task_id}.jsonl", "model_call",
                    f"{delegation.role} ({role_cfg.model}) wrote {len(written)} file(s): {result.summary[:300]}",
                    {**result.to_dict(), "written": written})
            return {"ok": True, "role": delegation.role, "files_changed": written, "summary": result.summary, "notes": result.notes}
        except ResourceBlockedError:
            raise  # resource admission control: propagate, never swallow as a worker failure
        except Exception as exc:
            _append(self.transcript_dir / f"{task_id}.jsonl", "parse_error",
                    f"{delegation.role} failed: {exc}", {})
            return {"ok": False, "role": delegation.role, "error": f"{type(exc).__name__}: {exc}"}

    # ---------------------------------------------------------------- context building

    def _repo_context(self, worktree: Path) -> str:
        try:
            entries = tool_layer.list_dir(worktree, ".")
        except tool_layer.ToolError as exc:
            return f"(repo listing unavailable: {exc})"
        lines = [f"{e['type']}: {e['name']}" for e in entries]
        return "\n".join(lines)[:24000]


def _worker_system_prompt(role: str) -> str:
    from .agents import get_role
    return get_role(role).system_prompt


def _persist_worker_files(worktree: Path, result) -> list[str]:
    """Write worker-emitted file contents into the task worktree. Returns the relative paths written.

    Safety: absolute paths, '..' traversal, symlink escapes, and '.git' pointer files are rejected —
    workers may only touch real files inside the worktree. A per-file size cap mirrors tools.write_file.
    A rejected path fails the whole delegation loudly rather than writing outside the sandbox.
    """
    written: list[str] = []
    for rel, content in sorted(result.files.items()):
        candidate = (rel or "").strip()
        if not candidate or candidate.startswith("/") or ".." in Path(candidate).parts:
            raise ValueError(f"worker produced unsafe file path {rel!r} — refusing to write outside the worktree")
        if ".git" in Path(candidate).parts:
            raise ValueError(f"worker produced path {rel!r} touching .git — refusing to corrupt the worktree's git wiring")
        data = content.encode("utf-8")
        if len(data) > tool_layer.MAX_WRITE_BYTES:
            raise ValueError(f"worker file {rel!r} too large ({len(data)} bytes > {tool_layer.MAX_WRITE_BYTES} cap)")
        try:
            # resolve_in_repo resolves symlinks and rejects anything escaping the worktree root
            dest = tool_layer.resolve_in_repo(worktree, candidate)
        except tool_layer.ToolError as exc:
            raise ValueError(f"worker produced unsafe file path {rel!r} — refusing to write outside the worktree") from exc
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        written.append(candidate)
    return written


def _extract_json(text: str) -> dict:
    from .schemas import parse_json_object
    return parse_json_object(text)


def _grounding(worktree: Path, paths: list[str]) -> dict:
    from .grounding import grounding_lint
    return grounding_lint(worktree, paths)


def _append(transcript_path: Path, entry_type: str, content: str, data: dict, task_id: str = "") -> None:
    from .transcript import TranscriptEntry, append
    append(transcript_path, TranscriptEntry(
        type=entry_type, content=content, task_id=task_id or transcript_path.stem, data=data or {},
    ))