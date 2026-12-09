"""Offline tests for schemas + director action loop (no LM Studio needed)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codecrew import db as codecrew_db
from codecrew.config import AppConfig, RoleConfig, BudgetPolicy, TierPolicy, LearningBounds
from codecrew.schemas import (
    SchemaError, DirectorAction, WorkerResult, ReviewVerdict, parse_json_object,
)
from codecrew.director import DirectorLoop


def test_config() -> AppConfig:
    return AppConfig(
        roles={
            "director": RoleConfig(model="dir-model", max_tokens=1000),
            "implementer": RoleConfig(model="work-model", max_tokens=1000),
            "test_writer": RoleConfig(model="work-model"),
            "reviewer": RoleConfig(model="rev-model"),
            "fixer": RoleConfig(model="work-model"),
        },
        budgets=BudgetPolicy(max_loops_per_task=6, daily_token_budget=100000,
                             max_task_wall_clock_seconds=60, daily_wall_clock_seconds=3600),
        learning=LearningBounds(enabled=True),
        tiers=TierPolicy(default_tier="suggest"),
    )


class TestParseJsonObject(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(parse_json_object('{"action": "done"}'), {"action": "done"})

    def test_fenced(self):
        self.assertEqual(parse_json_object('```json\n{"a": 1}\n```'), {"a": 1})

    def test_preamble(self):
        self.assertEqual(parse_json_object('Here you go: {"a": 1} hope that helps'), {"a": 1})

    def test_empty_raises(self):
        with self.assertRaises(SchemaError):
            parse_json_object("")

    def test_no_json_raises(self):
        with self.assertRaises(SchemaError):
            parse_json_object("just some text, no braces")

    def test_non_object_raises(self):
        with self.assertRaises(SchemaError):
            parse_json_object("[1, 2, 3]")


class TestDirectorAction(unittest.TestCase):
    def test_delegate(self):
        a = DirectorAction.from_dict({"action": "delegate", "role": "implementer", "instruction": "do the thing"})
        self.assertEqual(a.action, "delegate")
        self.assertEqual(a.delegations[0].role, "implementer")

    def test_bad_role_rejected(self):
        with self.assertRaises(SchemaError):
            DirectorAction.from_dict({"action": "delegate", "role": "wizard", "instruction": "x"})

    def test_fan_out_cap(self):
        data = {"action": "fan_out", "delegations": [{"role": "implementer", "instruction": f"t{i}"} for i in range(9)]}
        with self.assertRaises(SchemaError):
            DirectorAction.from_dict(data)

    def test_done_requires_summary(self):
        with self.assertRaises(SchemaError):
            DirectorAction.from_dict({"action": "done"})

    def test_escalate_requires_reason(self):
        with self.assertRaises(SchemaError):
            DirectorAction.from_dict({"action": "escalate"})

    def test_unknown_action_rejected(self):
        with self.assertRaises(SchemaError):
            DirectorAction.from_dict({"action": "teleport"})


class TestReviewVerdict(unittest.TestCase):
    def test_pass_no_issues(self):
        v = ReviewVerdict.from_dict({"verdict": "pass", "issues": []})
        self.assertEqual(v.verdict, "pass")

    def test_pass_with_issues_rejected(self):
        with self.assertRaises(SchemaError):
            ReviewVerdict.from_dict({"verdict": "pass", "issues": ["x"]})

    def test_needs_fixes_requires_issues(self):
        with self.assertRaises(SchemaError):
            ReviewVerdict.from_dict({"verdict": "needs_fixes", "issues": []})


class TestDirectorLoop(unittest.TestCase):
    def _loop(self, responses, cfg=None, db=None, transcripts=None):
        cfg = cfg or test_config()
        tmp = Path(tempfile.mkdtemp())
        db_path = tmp / "test.db"
        codecrew_db.init_db(db_path)
        # the director loop records stages against a real task row — create one
        task = codecrew_db.create_task(db_path, "test goal", str(tmp), task_type="general")
        calls = []

        def call_model(model, system, user):
            calls.append(user)
            if not responses:
                raise AssertionError("director loop called the model more times than scripted")
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item, 100

        loop = DirectorLoop(
            cfg, call_model=call_model,
            execute_action=lambda action: {"ok": True, "echo": action.action},
            db_path=str(db_path), transcript_path=str(tmp / "t.jsonl"),
            task_id=task["id"], goal="test goal", repo_context="file: a.py",
        )
        return loop, calls, db_path, tmp

    def test_done_terminates(self):
        loop, calls, db_path, tmp = self._loop([
            '{"action": "list_dir", "path": "."}',
            '{"action": "done", "summary": "finished", "files_changed": [], "risks": []}',
        ])
        outcome = loop.run()
        self.assertEqual(outcome["status"], "done")
        self.assertEqual(outcome["summary"], "finished")
        self.assertEqual(len(calls), 2)
        # transcript has entries
        lines = (tmp / "t.jsonl").read_text().splitlines()
        self.assertTrue(any('"tool_action"' in l for l in lines))

    def test_escalate_blocks(self):
        loop, _, db_path, tmp = self._loop(['{"action": "escalate", "reason": "stuck"}'])
        outcome = loop.run()
        self.assertEqual(outcome["status"], "blocked")
        self.assertEqual(outcome["failure_kind"], "escalated")

    def test_budget_exhaustion_blocks_honestly(self):
        cfg = test_config()
        object.__setattr__(cfg, "budgets", BudgetPolicy(max_loops_per_task=2, daily_token_budget=100000,
                                                         max_task_wall_clock_seconds=600, daily_wall_clock_seconds=3600))
        loop, _, db_path, tmp = self._loop([
            '{"action": "list_dir", "path": "."}',
        ] * 10, cfg=cfg)
        outcome = loop.run()
        self.assertEqual(outcome["status"], "blocked")
        self.assertIn("budget", outcome["blocked_reason"])

    def test_per_task_token_budget_blocks(self):
        # the per-task token gate must be its own knob — conflating it with the daily budget
        # (2M) made it dead code: no single task could ever exhaust it
        cfg = test_config()
        object.__setattr__(cfg, "budgets", BudgetPolicy(max_loops_per_task=100, daily_token_budget=10_000_000,
                                                         max_task_token_budget=250, max_task_wall_clock_seconds=600,
                                                         daily_wall_clock_seconds=3600))
        loop, _, db_path, tmp = self._loop(['{"action": "list_dir", "path": "."}'] * 10, cfg=cfg)
        outcome = loop.run()
        self.assertEqual(outcome["status"], "blocked")
        self.assertEqual(outcome["failure_kind"], "budget")
        self.assertIn("token budget", outcome["blocked_reason"])

    def test_repeated_parse_errors_block(self):
        loop, _, db_path, tmp = self._loop(["not json at all"] * 10)
        outcome = loop.run()
        self.assertEqual(outcome["status"], "blocked")
        self.assertEqual(outcome["failure_kind"], "planner")
        lines = (tmp / "t.jsonl").read_text().splitlines()
        self.assertTrue(any('"parse_error"' in l for l in lines))

    def test_single_parse_error_gets_one_retry(self):
        # first response bad, second good → loop recovers (one stricter retry per failure)
        loop, calls, _, tmp = self._loop([
            "garbage",
            '{"action": "done", "summary": "ok"}',
        ])
        outcome = loop.run()
        self.assertEqual(outcome["status"], "done")


class TestWorkerResult(unittest.TestCase):
    def test_valid(self):
        r = WorkerResult.from_dict({"files_changed": ["a.py"], "summary": "did it", "notes": ""}, role="implementer")
        self.assertEqual(r.files_changed, ["a.py"])

    def test_missing_summary_rejected(self):
        with self.assertRaises(SchemaError):
            WorkerResult.from_dict({"files_changed": []})


if __name__ == "__main__":
    unittest.main()