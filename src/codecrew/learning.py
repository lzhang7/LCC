"""Learning layer (§8) — reward/penalty scoring + lessons + pending recommendations.

Honest framing (same as §8): this is NOT gradient descent or fine-tuning. It is a directional
scoring loop over task outcomes that adjusts behavior within configured bounds: prompt content
(lesson injection into future director prompts), and recorded pending recommendations for human
approval — model-assignment changes are NEVER applied silently. Every adjustment lands in the
append-only outcomes/lessons/recommendations tables and is logged to the transcript with its reason.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from . import db as codecrew_db

# Stage → role mapping for per-role success rates (§8 policy adaptation).
STAGE_TO_ROLE = {
    "plan": "director",
    "implement": "implementer",
    "test_writer": "test_writer",
    "review": "reviewer",
}

# Deterministic directional scores (§8). Range [-1, 1]; higher is better. Directional only —
# small samples mean these are signals for humans to review, not ground truth.
SCORE_PLAN_OK = 0.5
SCORE_PLAN_FAIL = -0.3
SCORE_IMPLEMENT_OK = 0.5
SCORE_IMPLEMENT_FAIL = -0.4
SCORE_TEST_WRITER_OK = 0.3
SCORE_TEST_WRITER_FAIL = -0.2
SCORE_TESTS_PASSED = 1.0
SCORE_TESTS_FAILED = -0.8
SCORE_REVIEW_PASS = 1.0
SCORE_REVIEW_NEEDS_FIXES = 0.0
SCORE_REVIEW_REJECT = -0.6

# Task-level final score by failure kind (reviewed → +1.0).
TASK_SCORES = {
    "tests": -0.7,
    "reviewer": -0.6,
    "fix": -0.5,
    "implementer": -0.4,
    "test_writer": -0.3,
    "resource": -0.3,
    "planner": -0.3,
    "worktree": -0.2,
    "intake": -0.1,
    # failure kinds the director loop / orchestrator actually emit:
    "budget": -0.3,       # honest block: loop/wall-clock/token budget exhausted
    "escalated": -0.3,    # honest block: director escalated to a human
    "grounding": -0.5,    # claimed files that do not exist — a hallucination signal
}

VALID_RECOMMENDATION_KINDS = {"model_fallback", "escalate"}
WORKER_ROLES = ("implementer", "test_writer", "reviewer", "fixer")
DEFAULT_RECENT_TASKS = 10
MIN_LESSON_FAILURES = 2   # a task type must fail this many times before a lesson is written
MAX_LESSONS_INJECTED = 5


def classify_task(goal: str) -> str:
    """Best-effort keyword classification of the goal into a task type. Pure function.

    Types are deliberately coarse (bugfix/feature/test/docs/general) — lessons and failure counts
    group by this bucket, so over-splitting would fragment small samples.
    """
    text = (goal or "").lower()
    if any(w in text for w in ("fix", "bug", "broken", "regression", "crash", "error")):
        return "bugfix"
    if any(w in text for w in ("test", "spec", "coverage")):
        return "test"
    if any(w in text for w in ("readme", "docs", "documentation", "docstring", "changelog")):
        return "docs"
    if any(w in text for w in ("add", "implement", "create", "build", "feature", "support")):
        return "feature"
    return "general"


def task_score(status: str, failure_kind: str | None) -> float:
    if status == "reviewed" or status == "plan_ready":
        return 1.0
    return TASK_SCORES.get(failure_kind or "", -0.3)


def record_outcome(db_path: str | Path, task_id: str, stage: str, score: float, signals: dict | None = None) -> int:
    """Record one outcome row (§8). Raises DatabaseError on invalid input — callers decide whether to swallow."""
    return codecrew_db.add_outcome(db_path, task_id, score, stage=stage, signals=signals or {})


def list_outcomes(db_path: str | Path, limit: int = 20) -> list[dict]:
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT o.*, t.goal AS task_goal FROM outcomes o JOIN tasks t ON t.id = o.task_id ORDER BY o.id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["signals"] = json.loads(d.get("signals") or "{}")
        except json.JSONDecodeError:
            d["signals"] = {}
        out.append(d)
    return out


def recent_failures(db_path: str | Path, task_type: str, limit: int = DEFAULT_RECENT_TASKS) -> list[dict]:
    """Recent tasks of the same type that ended blocked/failed (or scored negative at task level)."""
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT t.id AS task_id, t.status AS status, o.score AS score FROM tasks t "
            "JOIN outcomes o ON o.task_id = t.id AND o.stage = 'task' "
            "WHERE t.task_type = ? ORDER BY o.created_at DESC LIMIT ?",
            (task_type, limit),
        ).fetchall()
    failures = []
    for r in rows:
        d = dict(r)
        if d["status"] in {"blocked", "failed"} or (d["score"] is not None and d["score"] < 0):
            failures.append(d)
    return failures


def maybe_write_lesson(db_path: str | Path, task_id: str, task_type: str, failure_kind: str | None, status: str) -> dict | None:
    """Write a lesson when this task type has failed >= MIN_LESSON_FAILURES times recently.

    Deterministic template (no LLM call) — honest provenance in signals; director-distilled lessons
    are a documented follow-up, not silently faked here. Returns the lesson row or None.
    """
    failures = recent_failures(db_path, task_type)
    if len(failures) < MIN_LESSON_FAILURES:
        return None
    ids = [f["task_id"] for f in failures]
    lesson = (
        f"Tasks of type '{task_type}' have failed {len(failures)} time(s) recently "
        f"(e.g. task {ids[0]}: {failure_kind or status}). Consider smaller scope, stricter constraints, "
        "or a different worker model before retrying this class of task."
    )
    lesson_id = codecrew_db.add_lesson(
        db_path, task_type=task_type, lesson=lesson, confidence=0.6, source_task_id=task_id,
    )
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
    return dict(row) if row else None


def render_lessons_block(lessons: list[dict]) -> str:
    """Render the lessons block injected into future director prompts (§8 policy adaptation)."""
    if not lessons:
        return ""
    lines = ["Lessons from past tasks of this type (advisory — do not bypass safety gates):"]
    for i, l in enumerate(lessons[:MAX_LESSONS_INJECTED], 1):
        conf = float(l.get("confidence", 0.5))
        lines.append(f"{i}. [confidence {conf:.2f}] {l['lesson']}")
    return "\n".join(lines)


def role_pass_rates(db_path: str | Path, limit: int = DEFAULT_RECENT_TASKS) -> dict[str, dict]:
    """Per-role directional pass rate over recent tasks (§8 policy adaptation).

    Mean outcome score per stage group (plan→director, implement→implementer, ...) across the last
    `limit` task records that have any outcomes for that stage. Directional only — small samples.
    """
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT o.stage AS stage, o.score AS score FROM outcomes o JOIN tasks t ON t.id = o.task_id "
            "WHERE o.stage IN ('plan', 'implement', 'test_writer', 'review') "
            "ORDER BY o.created_at DESC LIMIT ?",
            (limit * 4,),
        ).fetchall()
    by_stage: dict[str, list[float]] = {}
    for r in rows:
        by_stage.setdefault(r["stage"], []).append(float(r["score"]))
    rates: dict[str, dict] = {}
    for stage, scores in by_stage.items():
        role = STAGE_TO_ROLE.get(stage)
        if not role:
            continue
        rates[role] = {"mean_score": sum(scores) / len(scores), "samples": len(scores)}
    return rates


def maybe_raise_recommendations(db_path: str | Path, task_id: str, config: Any) -> list[dict]:
    """Raise pending recommendations (never applied silently — §8 policy adaptation + escalation tuning).

    - model_fallback: a worker role's recent mean score is below the configured threshold.
    - escalate: this task failed and its type has >= MIN_LESSON_FAILURES recent failures.
    Returns the created recommendation rows (empty list if none warranted).
    """
    created: list[dict] = []
    threshold = float(getattr(config.learning, "min_pass_rate_threshold", 0.5))
    rates = role_pass_rates(db_path)
    for role in WORKER_ROLES:
        r = rates.get(role)
        if not r or r["samples"] < 2:
            continue
        # mean score is directional; compare against threshold mapped onto [-1, 1] as (threshold - 0.5) * 2
        # so a 50% pass rate maps to ~0.0 and the comparison stays meaningful on the same scale.
        if r["mean_score"] < (threshold - 0.5) * 2:
            rec = codecrew_db.add_recommendation(
                db_path, kind="model_fallback", role=role, source_task_id=task_id,
                detail=f"role '{role}' mean score {r['mean_score']:.2f} over last {r['samples']} stage outcome(s) is below the configured threshold ({threshold:.0%} pass rate) — consider an alternative model from config; approval required, never applied silently",
            )
            created.append(rec)

    # escalation tuning: repeated failures of this task type → needs-attention recommendation
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        row = conn.execute("SELECT status, task_type, goal FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row and row[0] in {"blocked", "failed"}:
        failures = recent_failures(db_path, row[1] or classify_task(row[2] or ""))
        if len(failures) >= MIN_LESSON_FAILURES:
            rec = codecrew_db.add_recommendation(
                db_path, kind="escalate", role="", source_task_id=task_id,
                detail=f"task type '{row[1]}' has {len(failures)} recent failure(s) — consider human review before retrying this class of task",
            )
            created.append(rec)
    return created


def finalize_task(db_path: str | Path, task_id: str, status: str, failure_kind: str | None, fix_iterations: int, config: Any) -> dict:
    """Record the task-level outcome and raise lessons/recommendations (§8). Called once per run.

    Ordering matters: the task-level outcome is recorded BEFORE lesson/recommendation checks so the
    current failure counts toward same-type failure history. Never raises for expected failures —
    callers wrap this in try/except and treat it as non-fatal bookkeeping.
    """
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        row = conn.execute("SELECT status, task_type, goal FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise codecrew_db.DatabaseError(f"task not found: {task_id!r}")
    task_type = row[1] or classify_task(row[2] or "")
    score = task_score(status, failure_kind)
    outcome_id = record_outcome(db_path, task_id, "task", score, {
        "task_type": task_type, "failure_kind": failure_kind or "", "fix_iterations": fix_iterations,
    })
    lesson = maybe_write_lesson(db_path, task_id, task_type, failure_kind, status)
    recs = maybe_raise_recommendations(db_path, task_id, config)
    return {
        "task_type": task_type,
        "outcome_id": outcome_id,
        "score": score,
        "lesson_written": lesson,
        "recommendations": recs,
    }
