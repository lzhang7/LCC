"""Offline tests for orchestrator, triggers, digest, bakeoff, db, and the web app."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codecrew import db as codecrew_db
from codecrew.config import AppConfig, RoleConfig, BudgetPolicy, TierPolicy, LearningBounds, ResourcePolicy
from codecrew.orchestrator import Orchestrator, OrchestratorError
from codecrew.triggers import TriggerEvent, emit_event_file, ingest_events, install_git_hooks, sweep_repo, TriggerError
from codecrew.digest import build_digest
from codecrew.bakeoff import run_bakeoff, classify_response
from codecrew.resource import AdmissionDecision
from codecrew import resource as resource_mod


def make_config(daily_token_budget=1_000_000) -> AppConfig:
    return AppConfig(
        roles={
            "director": RoleConfig(model="dir-model", max_tokens=1000),
            "implementer": RoleConfig(model="work-model", max_tokens=1000),
            "test_writer": RoleConfig(model="work-model"),
            "reviewer": RoleConfig(model="rev-model"),
            "fixer": RoleConfig(model="work-model"),
        },
        budgets=BudgetPolicy(max_loops_per_task=6, daily_token_budget=daily_token_budget,
                             max_task_wall_clock_seconds=60, daily_wall_clock_seconds=3600),
        learning=LearningBounds(enabled=True),
        tiers=TierPolicy(default_tier="suggest"),
        resource=ResourcePolicy(),
    )


def allow_all_gate(model, ctx):
    return AdmissionDecision(allowed=True, reasons=[])


def make_git_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@test.local"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    (path / "hello.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=True, capture_output=True)


class FakeModel:
    """Scripted (model, system, user) -> (content, tokens) fake with call log."""
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, model, system, user):
        self.calls.append((model, system, user))
        if not self.responses:
            raise AssertionError("more model calls than scripted")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item, 50


class TestOrchestrator(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        make_git_repo(self.repo)
        self.db_path = self.tmp / "crew.db"
        self.transcripts = self.tmp / "transcripts"

    def _orch(self, fake, cfg=None):
        return Orchestrator(cfg or make_config(), self.db_path, self.transcripts,
                            call_model=fake, resource_gate=allow_all_gate)

    def test_submit_creates_task(self):
        orch = self._orch(FakeModel([]))
        task = orch.submit("add a docstring", str(self.repo))
        self.assertEqual(task["status"], "pending")
        self.assertEqual(task["source"], "human")

    def test_observe_tier_blocks_intake(self):
        codecrew_db.set_repo_tier(self.db_path, str(self.repo), "observe")
        orch = self._orch(FakeModel([]))
        with self.assertRaises(OrchestratorError):
            orch.submit("add a docstring", str(self.repo))
        events = codecrew_db.list_events(self.db_path)
        self.assertEqual(len(events), 1)

    def test_budget_governor_blocks(self):
        cfg = make_config(daily_token_budget=10)
        orch = self._orch(FakeModel([]), cfg)
        codecrew_db.record_usage(self.db_path, __import__("datetime").datetime.now(__import__("datetime").timezone.utc).date().isoformat(), tokens=100)
        with self.assertRaises(OrchestratorError):
            orch.submit("anything", str(self.repo))

    def test_run_task_end_to_end_with_fake_model(self):
        fake = FakeModel([
            # director loop 1: read a file, then done
            '{"action": "read_file", "path": "hello.py"}',
            '{"action": "done", "summary": "added docstring", "files_changed": ["hello.py"], "risks": []}',
        ])
        orch = self._orch(fake)
        task = orch.submit("improve hello.py", str(self.repo))
        outcome = orch.run_task(task["id"])
        self.assertEqual(outcome.status, "complete")
        final = codecrew_db.get_task(self.db_path, task["id"])
        self.assertEqual(final["status"], "complete")
        # transcript written
        self.assertTrue((self.transcripts / f"{task['id']}.jsonl").exists())

    def test_grounding_lint_blocks_fake_claims(self):
        fake = FakeModel([
            '{"action": "done", "summary": "done", "files_changed": ["does_not_exist.py"], "risks": []}',
        ])
        orch = self._orch(fake)
        task = orch.submit("ghost work", str(self.repo))
        outcome = orch.run_task(task["id"])
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.failure_kind, "grounding")

    def test_escalate_from_director_blocks(self):
        fake = FakeModel(['{"action": "escalate", "reason": "cannot proceed"}'])
        orch = self._orch(fake)
        task = orch.submit("impossible", str(self.repo))
        outcome = orch.run_task(task["id"])
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.failure_kind, "escalated")

    def test_swap_tolerance_allows_residual_swap(self):
        # macOS swap is a lagging indicator; a configured tolerance must not block dispatch
        snap = resource_mod.MemorySnapshot(swap_used_mb=2048.0)
        decision = resource_mod.check_admission(
            snapshot=snap, resident_models=[], requested_model="m", context_length=4096,
            swap_tolerance_mb=4096.0,
        )
        self.assertTrue(decision.allowed)
        # but swap beyond tolerance still blocks, honestly
        snap2 = resource_mod.MemorySnapshot(swap_used_mb=8192.0)
        decision2 = resource_mod.check_admission(
            snapshot=snap2, resident_models=[], requested_model="m", context_length=4096,
            swap_tolerance_mb=4096.0,
        )
        self.assertFalse(decision2.allowed)
        self.assertIn("swap", decision2.reasons[0])

    def test_resource_gate_block_propagates_as_resource_failure(self):
        def deny_gate(model, ctx):
            return AdmissionDecision(allowed=False, reasons=["swap pressure detected"])

        fake = FakeModel(['{"action": "list_dir", "path": "."}'] * 5)
        orch = Orchestrator(make_config(), self.db_path, self.transcripts,
                            call_model=fake, resource_gate=deny_gate)
        task = orch.submit("anything", str(self.repo))
        outcome = orch.run_task(task.id if hasattr(task, "id") else task["id"])
        self.assertEqual(outcome.status, "blocked")
        self.assertEqual(outcome.failure_kind, "resource")
        self.assertIn("swap pressure", outcome.detail)

    def test_unexpected_failure_marks_task_failed_not_running(self):
        # always-on safety: an unexpected exception mid-run must not leave the task 'running' forever
        from codecrew import worktree as wt_mod
        orch = self._orch(FakeModel([]))
        task = orch.submit("anything", str(self.repo))
        orig = wt_mod.create_worktree
        def boom(*a, **k):
            raise RuntimeError("unexpected")
        wt_mod.create_worktree = boom
        try:
            with self.assertRaises(RuntimeError):
                orch.run_task(task["id"])
        finally:
            wt_mod.create_worktree = orig
        final = codecrew_db.get_task(self.db_path, task["id"])
        self.assertEqual(final["status"], "failed")

    def test_no_client_refuses_to_fabricate(self):
        orch = Orchestrator(make_config(), self.db_path, self.transcripts, call_model=None, resource_gate=allow_all_gate)
        task = orch.submit("needs a model", str(self.repo))
        outcome = orch.run_task(task["id"])
        self.assertIn(outcome.status, ("blocked", "failed"))

    def test_fan_out_runs_parallel_delegations(self):
        # director fans out two delegations; the fake model answers both, then done
        fake = FakeModel([
            '{"action": "fan_out", "delegations": ['
            '{"role": "implementer", "instruction": "a"},'
            '{"role": "test_writer", "instruction": "b"}]}',
            '{"files": {}, "summary": "impl done"}',
            '{"files": {}, "summary": "tests done"}',
            '{"action": "done", "summary": "finished", "files_changed": [], "risks": []}',
        ])
        orch = self._orch(fake)
        task = orch.submit("parallel work", str(self.repo))
        outcome = orch.run_task(task["id"])
        self.assertEqual(outcome.status, "complete")
        # both worker models were called
        models_called = {c[0] for c in fake.calls}
        self.assertIn("work-model", models_called)

    def test_worker_files_are_persisted_into_worktree(self):
        # the live E2E failure mode: workers claimed files that never landed on disk.
        # now workers carry contents and the orchestrator persists them.
        fake = FakeModel([
            '{"action": "delegate", "role": "implementer", "instruction": "create hello.txt"}',
            '{"files": {"hello.txt": "hello world\\n"}, "summary": "wrote hello.txt"}',
            '{"action": "done", "summary": "finished", "files_changed": ["hello.txt"], "risks": []}',
        ])
        orch = self._orch(fake)
        task = orch.submit("write hello", str(self.repo))
        outcome = orch.run_task(task["id"])
        self.assertEqual(outcome.status, "complete")
        # find the worktree the orchestrator used and verify the file is real
        found = list(self.repo.parent.rglob("hello.txt"))
        self.assertTrue(found, "worker-emitted file was not persisted anywhere")
        self.assertEqual(found[0].read_text(encoding="utf-8"), "hello world\n")

    def test_unsafe_worker_path_is_rejected(self):
        from codecrew.orchestrator import _persist_worker_files
        from codecrew.schemas import WorkerResult
        wr = WorkerResult(role="implementer", files={"../escape.txt": "x"}, summary="s")
        with self.assertRaises(ValueError):
            _persist_worker_files(Path(tempfile.mkdtemp()), wr)
        wr2 = WorkerResult(role="implementer", files={"/etc/escape.txt": "x"}, summary="s")
        with self.assertRaises(ValueError):
            _persist_worker_files(Path(tempfile.mkdtemp()), wr2)

    def test_worker_symlink_escape_is_rejected(self):
        # a symlink inside the repo must not let a worker write outside the worktree
        from codecrew.orchestrator import _persist_worker_files
        from codecrew.schemas import WorkerResult
        wt = Path(tempfile.mkdtemp())
        outside = Path(tempfile.mkdtemp())
        (wt / "evil").symlink_to(outside, target_is_directory=True)
        wr = WorkerResult(role="implementer", files={"evil/pwned.txt": "x"}, summary="s")
        with self.assertRaises(ValueError):
            _persist_worker_files(wt, wr)
        self.assertEqual(list(outside.iterdir()), [])

    def test_worker_git_pointer_and_oversize_rejected(self):
        from codecrew.orchestrator import _persist_worker_files
        from codecrew.schemas import WorkerResult
        from codecrew import tools as tool_layer
        wt = Path(tempfile.mkdtemp())
        # .git is a file in a linked worktree — overwriting it would corrupt git wiring
        wr = WorkerResult(role="implementer", files={".git": "x"}, summary="s")
        with self.assertRaises(ValueError):
            _persist_worker_files(wt, wr)
        # per-file size cap mirrors tools.write_file
        wr2 = WorkerResult(role="implementer", files={"big.txt": "x" * (tool_layer.MAX_WRITE_BYTES + 1)}, summary="s")
        with self.assertRaises(ValueError):
            _persist_worker_files(wt, wr2)

    def test_resource_gate_counts_unloaded_requested_model(self):
        # a dispatch for a not-yet-loaded model must count its catalog size + KV toward the
        # ceiling — otherwise the gate undercounts exactly when a new model would load
        snap = resource_mod.MemorySnapshot(swap_used_mb=0.0, physical_bytes=128_000_000_000)
        catalog = [
            resource_mod.ModelInfo(key="dir-model", size_bytes=30_000_000_000,
                                  loaded_instances=[resource_mod.LoadedInstance(id="i1", context_length=131072)]),
            resource_mod.ModelInfo(key="worker-model", size_bytes=20_000_000_000, loaded_instances=[]),
        ]
        cfg = make_config()
        object.__setattr__(cfg, "resource", ResourcePolicy(hard_memory_ceiling_gb=40.0))
        orch = Orchestrator(cfg, self.db_path, self.transcripts, call_model=FakeModel([]),
                            resource_gate=allow_all_gate)
        orig_collect, orig_fetch = resource_mod.collect_memory, resource_mod.fetch_models
        resource_mod.collect_memory = lambda: snap
        resource_mod.fetch_models = lambda *a, **k: catalog
        try:
            decision = orch._default_resource_gate("worker-model", 32768)
        finally:
            resource_mod.collect_memory, resource_mod.fetch_models = orig_collect, orig_fetch
        # 30 GB loaded + 20 GB newly-loaded + KV for both must be visible in the estimate
        self.assertGreater(decision.footprint_gb, 50.0)
        self.assertFalse(decision.allowed)  # ceiling is 40 GB — the gate must now block honestly

    def test_learning_scores_cover_actual_failure_kinds(self):
        from codecrew.learning import task_score, TASK_SCORES
        for kind in ("budget", "escalated", "grounding", "resource", "planner", "worktree"):
            self.assertIn(kind, TASK_SCORES)
        self.assertEqual(task_score("blocked", "grounding"), -0.5)


class TestTriggers(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.events_dir = self.tmp / "events"

    def test_emit_and_ingest_roundtrip(self):
        event = TriggerEvent.from_dict({"kind": "manual", "repo_path": str(self.tmp), "payload": {"goal": "x"}})
        emit_event_file(self.events_dir, event)
        seen = []
        consumed = ingest_events(self.events_dir, seen.append)
        self.assertEqual(len(consumed), 1)
        self.assertEqual(seen[0].kind, "manual")
        # event file removed after successful ingestion
        self.assertEqual(list(self.events_dir.glob("*.json")), [])

    def test_malformed_event_quarantined_not_dropped(self):
        self.events_dir.mkdir()
        (self.events_dir / "bad.json").write_text("{not json", encoding="utf-8")
        consumed = ingest_events(self.events_dir, lambda e: None)
        self.assertEqual(consumed, [])
        self.assertTrue(list(self.events_dir.glob("*.bad")))

    def test_handler_failure_quarantines(self):
        event = TriggerEvent.from_dict({"kind": "sweep", "repo_path": str(self.tmp), "payload": {}})
        emit_event_file(self.events_dir, event)

        def bad_handler(e):
            raise RuntimeError("boom")

        consumed = ingest_events(self.events_dir, bad_handler)
        self.assertEqual(consumed, [])
        self.assertTrue(list(self.events_dir.glob("*.failed")))

    def test_invalid_kind_rejected(self):
        with self.assertRaises(TriggerError):
            TriggerEvent.from_dict({"kind": "teleport", "repo_path": "/x"})

    def test_install_git_hooks(self):
        repo = self.tmp / "repo"
        make_git_repo(repo)
        paths = install_git_hooks(repo, self.events_dir)
        self.assertEqual(len(paths), 2)
        for p in paths:
            content = Path(p).read_text()
            self.assertIn("CodeCrewAgent", content)
            self.assertIn(str(repo.resolve()), content)

    def test_install_git_hooks_backs_up_human_hook(self):
        repo = self.tmp / "repo2"
        make_git_repo(repo)
        hook = repo / ".git" / "hooks" / "post-commit"
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text("#!/bin/sh\n# human hook\n", encoding="utf-8")
        install_git_hooks(repo, self.events_dir)
        backup = hook.with_suffix(hook.suffix + ".codecrew-backup")
        self.assertTrue(backup.exists())
        self.assertIn("human hook", backup.read_text())

    def test_sweep_repo(self):
        repo = self.tmp / "repo3"
        make_git_repo(repo)
        (repo / "todo.txt").write_text("TODO: fix this\nFIXME: that\n", encoding="utf-8")
        result = sweep_repo(repo, test_command="")
        self.assertTrue(result["is_git"])
        self.assertGreaterEqual(result["todo_count"], 2)


class TestDigest(unittest.TestCase):
    def test_empty_db_digest(self):
        tmp = Path(tempfile.mkdtemp())
        text = build_digest(tmp / "missing.db")
        self.assertIn("No database yet", text)

    def test_digest_with_data(self):
        tmp = Path(tempfile.mkdtemp())
        db_path = tmp / "crew.db"
        codecrew_db.init_db(db_path)
        task = codecrew_db.create_task(db_path, "a goal", str(tmp), source="test")
        codecrew_db.add_approval(db_path, "merge", "merge branch x")
        codecrew_db.add_lesson(db_path, "bugfix", "lesson text", 0.6)
        text = build_digest(db_path)
        self.assertIn("a goal", text)
        self.assertIn("merge branch x", text)
        self.assertIn("lesson text", text)


class TestBakeoff(unittest.TestCase):
    def test_classify_empty(self):
        ok, failure, _ = classify_response("", "worker")
        self.assertFalse(ok)
        self.assertEqual(failure, "empty")

    def test_classify_parse_error(self):
        ok, failure, _ = classify_response("no json here", "worker")
        self.assertFalse(ok)
        self.assertEqual(failure, "parse_error")

    def test_classify_schema_fail(self):
        ok, failure, _ = classify_response('{"files_changed": 5}', "worker")
        self.assertFalse(ok)
        self.assertEqual(failure, "schema_fail")

    def test_classify_ok(self):
        ok, failure, _ = classify_response('{"files_changed": [], "summary": "x"}', "worker")
        self.assertTrue(ok)

    def test_run_bakeoff_records_transport_failures(self):
        def bad_model(model, system, user):
            raise RuntimeError("connection refused")

        report = run_bakeoff(bad_model, ["m1", "m2"], [("worker", "prompt")])
        self.assertEqual(len(report.results), 2)
        self.assertTrue(all(not r.ok and r.failure == "transport" for r in report.results))
        summary = report.summary()
        self.assertEqual(len(summary), 2)
        self.assertEqual(summary[0]["ok_rate"], 0.0)


class TestDbExtensions(unittest.TestCase):
    def test_tiers(self):
        tmp = Path(tempfile.mkdtemp())
        db_path = tmp / "crew.db"
        rec = codecrew_db.set_repo_tier(db_path, str(tmp), "act_on_branch")
        self.assertEqual(rec["tier"], "act_on_branch")
        with self.assertRaises(codecrew_db.DatabaseError):
            codecrew_db.set_repo_tier(db_path, str(tmp), "god_mode")

    def test_approvals_once_only(self):
        tmp = Path(tempfile.mkdtemp())
        db_path = tmp / "crew.db"
        codecrew_db.init_db(db_path)
        a = codecrew_db.add_approval(db_path, "plan", "approve plan?")
        codecrew_db.decide_approval(db_path, a["id"], "approved")
        with self.assertRaises(codecrew_db.DatabaseError):
            codecrew_db.decide_approval(db_path, a["id"], "rejected")

    def test_usage_ledger_accumulates(self):
        tmp = Path(tempfile.mkdtemp())
        db_path = tmp / "crew.db"
        codecrew_db.record_usage(db_path, "2026-12-08", tokens=100, wall_clock_seconds=5)
        codecrew_db.record_usage(db_path, "2026-12-08", tokens=50, wall_clock_seconds=2)
        u = codecrew_db.get_usage(db_path, "2026-12-08")
        self.assertEqual(u["tokens"], 150)
        self.assertEqual(u["wall_clock_seconds"], 7)

    def test_events_lifecycle(self):
        tmp = Path(tempfile.mkdtemp())
        db_path = tmp / "crew.db"
        e = codecrew_db.add_event(db_path, "manual", str(tmp), {"goal": "g"})
        self.assertEqual(e["status"], "pending")
        d = codecrew_db.update_event_status(db_path, e["id"], "ignored")
        self.assertEqual(d["status"], "ignored")
        with self.assertRaises(codecrew_db.DatabaseError):
            codecrew_db.update_event_status(db_path, e["id"], "queued")


class _ASGIClient:
    """Sync wrapper over httpx.ASGITransport.

    The installed fastapi 0.104 / starlette 0.27 pair predates httpx 0.28's removal of
    TestClient's app= shortcut (same finding as CodeHost's test suite), so we drive the
    ASGI app directly.
    """
    def __init__(self, app):
        import httpx
        self._client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")

    def get(self, url, **kw):
        import asyncio
        return asyncio.run(self._client.get(url, **kw))

    def post(self, url, **kw):
        import asyncio
        return asyncio.run(self._client.post(url, **kw))


class TestWebapp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        make_git_repo(self.repo)
        self.db_path = self.tmp / "crew.db"
        self.transcripts = self.tmp / "transcripts"
        self.orch = Orchestrator(make_config(), self.db_path, self.transcripts,
                                 call_model=FakeModel([]), resource_gate=allow_all_gate)
        from codecrew.webapp import create_app
        app = create_app(make_config(), self.db_path, self.transcripts, orchestrator=self.orch)
        self.client = _ASGIClient(app)

    def test_health(self):
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 200)
        self.assertIn("lmstudio", r.json())

    def test_inbox_empty(self):
        r = self.client.get("/api/inbox")
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["tasks"], [])
        self.assertEqual(data["approvals"], [])

    def test_intake_and_task_detail(self):
        r = self.client.post("/api/tasks", json={"goal": "test goal", "repo_path": str(self.repo)})
        self.assertEqual(r.status_code, 200)
        task_id = r.json()["id"]
        r2 = self.client.get(f"/api/tasks/{task_id}")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json()["goal"], "test goal")

    def test_approvals_roundtrip(self):
        a = codecrew_db.add_approval(self.db_path, "plan", "need approval")
        r = self.client.post(f"/api/approvals/{a['id']}/decide", json={"status": "approved"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "approved")

    def test_tiers(self):
        r = self.client.post("/api/tiers", json={"repo_path": str(self.repo), "tier": "observe"})
        self.assertEqual(r.status_code, 200)
        r2 = self.client.get("/api/tiers")
        self.assertEqual(r2.json()[0]["tier"], "observe")

    def test_fleet(self):
        r = self.client.get("/api/fleet")
        self.assertEqual(r.status_code, 200)
        self.assertIn("lmstudio", r.json())

    def test_transcript_negative_offset_is_clamped(self):
        task = codecrew_db.create_task(self.db_path, "g", str(self.repo))
        from codecrew.transcript import TranscriptEntry, append
        append(self.transcripts / f"{task['id']}.jsonl",
               TranscriptEntry(type="report", content="done", task_id=task["id"]))
        r = self.client.get(f"/api/tasks/{task['id']}/transcript", params={"offset": -5})
        self.assertEqual(r.status_code, 200)
        # clamped to 0 → the single entry is returned, not sliced from the end
        self.assertEqual(len(r.json()["entries"]), 1)


if __name__ == "__main__":
    unittest.main()