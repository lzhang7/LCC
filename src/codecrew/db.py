"""SQLite records for tasks, stages, verdicts, outcomes, and lessons (§5, §8).

Plain sqlite3 — no ORM dependency. Every write is schema-checked at the boundary;
the transcript JSONL remains the streaming audit trail, this DB is the durable record.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    goal TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    constraints TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',   -- pending → running → complete/failed/blocked
    task_type TEXT NOT NULL DEFAULT '',       -- learning-layer bucket from classify_task (§8)
    model_assignment TEXT NOT NULL DEFAULT '',  -- snapshot of effective assignment (§5)
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    stage TEXT NOT NULL,
    status TEXT NOT NULL,                      -- running → complete/failed
    detail TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    stage TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL,                     -- pass | needs_fixes | reject
    issues TEXT NOT NULL DEFAULT '[]',         -- JSON array of strings
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    stage TEXT NOT NULL DEFAULT '',
    score REAL NOT NULL,                       -- directional reward/penalty (§8)
    signals TEXT NOT NULL DEFAULT '{}',        -- JSON object of raw signals
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lessons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_type TEXT NOT NULL,
    lesson TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.5,      -- in [0, 1]
    source_task_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                       -- model_fallback | escalate
    role TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',   -- pending → approved/rejected (never applied silently)
    source_task_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS repos (
    path TEXT PRIMARY KEY,
    tier TEXT NOT NULL DEFAULT 'suggest',     -- observe | suggest | act_on_branch | act_and_merge
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_path TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,                        -- git_hook | file_watch | sweep | manual
    payload TEXT NOT NULL DEFAULT '{}',          -- JSON object
    status TEXT NOT NULL DEFAULT 'pending',      -- pending → queued | blocked | ignored
    task_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,                          -- plan | merge | model_change
    status TEXT NOT NULL DEFAULT 'pending',        -- pending → approved | rejected | expired (lazy, no threads)
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS usage (
    day TEXT PRIMARY KEY,                         -- YYYY-MM-DD (UTC)
    tokens INTEGER NOT NULL DEFAULT 0,
    wall_clock_seconds REAL NOT NULL DEFAULT 0
);
"""

VALID_TASK_STATUSES = {"pending", "running", "complete", "failed", "blocked"}


class DatabaseError(ValueError):
    """Raised when a record fails validation or the database cannot be read."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """Idempotent column migrations for databases created before a column existed (§8 learning layer)."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(tasks)")]
    if "task_type" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN task_type TEXT NOT NULL DEFAULT ''")
    if "plan_only" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN plan_only INTEGER NOT NULL DEFAULT 0")
    if "source" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN source TEXT NOT NULL DEFAULT 'human'")


@contextlib.contextmanager
def _connect(path: str | Path):
    """Yield a connection that commits on success and always closes (sqlite3's own context manager does not close)."""
    path = Path(path)
    if not path.exists():
        raise DatabaseError(f"database not found: {path} (run init first)")
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    _ensure_columns(conn)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db(path: str | Path) -> None:
    """Create the database file and all tables (idempotent)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # NOTE: must not use _connect here — it raises when the file does not exist yet.
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(SCHEMA)
        _ensure_columns(conn)
        conn.commit()
    finally:
        conn.close()


def create_task(
    path: str | Path,
    goal: str,
    repo_path: str,
    constraints: str = "",
    model_assignment: str = "",
    task_type: str = "",
    plan_only: bool = False,
    source: str = "human",
) -> dict:
    if not isinstance(goal, str) or not goal.strip():
        raise DatabaseError(f"goal must be a non-empty string, got {goal!r}")
    if not isinstance(repo_path, str) or not repo_path.strip():
        raise DatabaseError(f"repo_path must be a non-empty string, got {repo_path!r}")
    path = Path(path)
    init_db(path)
    task_id = uuid.uuid4().hex[:12]
    now = _now_iso()
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO tasks (id, goal, repo_path, constraints, status, task_type, model_assignment, plan_only, source, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)",
            (task_id, goal.strip(), repo_path.strip(), constraints.strip(), task_type.strip() if isinstance(task_type, str) else "", model_assignment, 1 if plan_only else 0, source, now, now),
        )
        conn.commit()
    return get_task(path, task_id)


def get_task(path: str | Path, task_id: str) -> dict:
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise DatabaseError(f"task not found: {task_id!r}")
    return dict(row)


def update_task_status(path: str | Path, task_id: str, status: str) -> dict:
    if status not in VALID_TASK_STATUSES:
        raise DatabaseError(f"status must be one of {sorted(VALID_TASK_STATUSES)}, got {status!r}")
    with _connect(path) as conn:
        cur = conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?", (status, _now_iso(), task_id)
        )
        if cur.rowcount == 0:
            raise DatabaseError(f"task not found: {task_id!r}")
    return get_task(path, task_id)


def add_stage(path: str | Path, task_id: str, stage: str, status: str, detail: str = "") -> int:
    if not isinstance(stage, str) or not stage.strip():
        raise DatabaseError(f"stage must be a non-empty string, got {stage!r}")
    get_task(path, task_id)  # raises if the task does not exist
    with _connect(path) as conn:
        cur = conn.execute(
            "INSERT INTO stages (task_id, stage, status, detail, started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, stage.strip(), status, detail, _now_iso(), _now_iso()),
        )
        return int(cur.lastrowid)


def add_verdict(path: str | Path, task_id: str, verdict: str, issues: list[str] | None = None, reason: str = "", stage: str = "") -> int:
    if verdict not in {"pass", "needs_fixes", "reject"}:
        raise DatabaseError(f"verdict must be pass|needs_fixes|reject, got {verdict!r}")
    issues = list(issues or [])
    if not all(isinstance(i, str) and i.strip() for i in issues):
        raise DatabaseError("issues must be a list of non-empty strings")
    get_task(path, task_id)
    with _connect(path) as conn:
        cur = conn.execute(
            "INSERT INTO verdicts (task_id, stage, verdict, issues, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, stage, verdict, json.dumps(issues), reason, _now_iso()),
        )
        return int(cur.lastrowid)


def add_outcome(path: str | Path, task_id: str, score: float, stage: str = "", signals: dict | None = None) -> int:
    if not isinstance(score, (int, float)) or isinstance(score, bool):
        raise DatabaseError(f"score must be a number, got {score!r}")
    get_task(path, task_id)
    with _connect(path) as conn:
        cur = conn.execute(
            "INSERT INTO outcomes (task_id, stage, score, signals, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, stage, float(score), json.dumps(signals or {}), _now_iso()),
        )
        return int(cur.lastrowid)


def add_lesson(path: str | Path, task_type: str, lesson: str, confidence: float = 0.5, source_task_id: str = "") -> int:
    if not isinstance(task_type, str) or not task_type.strip():
        raise DatabaseError(f"task_type must be a non-empty string, got {task_type!r}")
    if not isinstance(lesson, str) or not lesson.strip():
        raise DatabaseError(f"lesson must be a non-empty string, got {lesson!r}")
    if not isinstance(confidence, (int, float)) or isinstance(confidence, bool) or not (0.0 <= confidence <= 1.0):
        raise DatabaseError(f"confidence must be a number in [0, 1], got {confidence!r}")
    init_db(path)
    with _connect(path) as conn:
        cur = conn.execute(
            "INSERT INTO lessons (task_type, lesson, confidence, source_task_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_type.strip(), lesson.strip(), float(confidence), source_task_id, _now_iso()),
        )
        return int(cur.lastrowid)


def list_lessons(path: str | Path, limit: int = 20, task_type: str | None = None) -> list[dict]:
    init_db(path)
    with _connect(path) as conn:
        if task_type is not None:
            rows = conn.execute(
                "SELECT * FROM lessons WHERE task_type = ? ORDER BY confidence DESC, id DESC LIMIT ?", (task_type, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM lessons ORDER BY confidence DESC, id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]

VALID_RECOMMENDATION_KINDS = {"model_fallback", "escalate"}
VALID_RECOMMENDATION_STATUSES = {"pending", "approved", "rejected"}


def add_recommendation(path: str | Path, kind: str, detail: str, role: str = "", source_task_id: str = "") -> dict:
    if kind not in VALID_RECOMMENDATION_KINDS:
        raise DatabaseError(f"kind must be one of {sorted(VALID_RECOMMENDATION_KINDS)}, got {kind!r}")
    if not isinstance(detail, str) or not detail.strip():
        raise DatabaseError(f"detail must be a non-empty string, got {detail!r}")
    init_db(path)
    with _connect(path) as conn:
        cur = conn.execute(
            "INSERT INTO recommendations (kind, role, detail, status, source_task_id, created_at) VALUES (?, ?, ?, 'pending', ?, ?)",
            (kind, role.strip() if isinstance(role, str) else "", detail.strip(), source_task_id, _now_iso()),
        )
        rec_id = int(cur.lastrowid)
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM recommendations WHERE id = ?", (rec_id,)).fetchone()
    return dict(row)


def list_recommendations(path: str | Path, status: str | None = None, limit: int = 50) -> list[dict]:
    init_db(path)
    with _connect(path) as conn:
        if status is not None:
            if status not in VALID_RECOMMENDATION_STATUSES:
                raise DatabaseError(f"status must be one of {sorted(VALID_RECOMMENDATION_STATUSES)}, got {status!r}")
            rows = conn.execute(
                "SELECT * FROM recommendations WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM recommendations ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [dict(r) for r in rows]


def set_recommendation_status(path: str | Path, rec_id: int, status: str) -> dict:
    """Record a human decision on a pending recommendation. Never applies anything silently (§8)."""
    if status not in {"approved", "rejected"}:
        raise DatabaseError(f"status must be 'approved' or 'rejected', got {status!r}")
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT status FROM recommendations WHERE id = ?", (rec_id,)).fetchone()
        if row is None:
            raise DatabaseError(f"recommendation not found: {rec_id!r}")
        if row[0] != "pending":
            raise DatabaseError(f"recommendation {rec_id} is already {row[0]} — only pending recommendations can be decided")
        conn.execute("UPDATE recommendations SET status = ? WHERE id = ?", (status, rec_id))
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM recommendations WHERE id = ?", (rec_id,)).fetchone()
    return dict(row)


# ---------------------------------------------------------------- repos / autonomy tiers

VALID_TIERS = {"observe", "suggest", "act_on_branch", "act_and_merge"}


def set_repo_tier(path: str | Path, repo_path: str, tier: str) -> dict:
    if tier not in VALID_TIERS:
        raise DatabaseError(f"tier must be one of {sorted(VALID_TIERS)}, got {tier!r}")
    if not isinstance(repo_path, str) or not repo_path.strip():
        raise DatabaseError(f"repo_path must be a non-empty string, got {repo_path!r}")
    init_db(path)
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO repos (path, tier, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(path) DO UPDATE SET tier = excluded.tier, updated_at = excluded.updated_at",
            (str(Path(repo_path).expanduser().resolve()), tier, _now_iso()),
        )
    return get_repo_tier(path, repo_path)


def get_repo_tier(path: str | Path, repo_path: str) -> dict:
    init_db(path)
    resolved = str(Path(repo_path).expanduser().resolve())
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM repos WHERE path = ?", (resolved,)).fetchone()
    if row is None:
        return {"path": resolved, "tier": "suggest", "updated_at": "", "default": True}
    return dict(row)


def list_repo_tiers(path: str | Path) -> list[dict]:
    init_db(path)
    with _connect(path) as conn:
        rows = conn.execute("SELECT * FROM repos ORDER BY path").fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- events (trigger queue)

VALID_EVENT_KINDS = {"git_hook", "file_watch", "sweep", "manual"}
VALID_EVENT_STATUSES = {"pending", "queued", "blocked", "ignored"}


def add_event(path: str | Path, kind: str, repo_path: str = "", payload: dict | None = None) -> dict:
    if kind not in VALID_EVENT_KINDS:
        raise DatabaseError(f"event kind must be one of {sorted(VALID_EVENT_KINDS)}, got {kind!r}")
    init_db(path)
    with _connect(path) as conn:
        cur = conn.execute(
            "INSERT INTO events (repo_path, kind, payload, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
            (str(repo_path or ""), kind, json.dumps(payload or {}), _now_iso()),
        )
        rec_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM events WHERE id = ?", (rec_id,)).fetchone()
    return dict(row)


def list_events(path: str | Path, status: str | None = None, limit: int = 100) -> list[dict]:
    init_db(path)
    with _connect(path) as conn:
        if status is not None:
            if status not in VALID_EVENT_STATUSES:
                raise DatabaseError(f"event status must be one of {sorted(VALID_EVENT_STATUSES)}, got {status!r}")
            rows = conn.execute("SELECT * FROM events WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(d.get("payload") or "{}")
        except json.JSONDecodeError:
            d["payload"] = {}
        out.append(d)
    return out


def update_event_status(path: str | Path, event_id: int, status: str, task_id: str = "") -> dict:
    if status not in VALID_EVENT_STATUSES:
        raise DatabaseError(f"event status must be one of {sorted(VALID_EVENT_STATUSES)}, got {status!r}")
    init_db(path)
    with _connect(path) as conn:
        cur = conn.execute(
            "UPDATE events SET status = ?, task_id = ? WHERE id = ? AND status = 'pending'",
            (status, task_id, event_id),
        )
        if cur.rowcount == 0:
            raise DatabaseError(f"event {event_id} not found or already decided")
        row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return dict(row)


# ---------------------------------------------------------------- approvals (first-class gates)

VALID_APPROVAL_KINDS = {"plan", "merge", "model_change"}
VALID_APPROVAL_STATUSES = {"pending", "approved", "rejected", "expired"}


def add_approval(path: str | Path, kind: str, detail: str, task_id: str = "") -> dict:
    if kind not in VALID_APPROVAL_KINDS:
        raise DatabaseError(f"approval kind must be one of {sorted(VALID_APPROVAL_KINDS)}, got {kind!r}")
    if not isinstance(detail, str) or not detail.strip():
        raise DatabaseError(f"approval detail must be a non-empty string, got {detail!r}")
    init_db(path)
    with _connect(path) as conn:
        cur = conn.execute(
            "INSERT INTO approvals (task_id, kind, status, detail, created_at) VALUES (?, ?, 'pending', ?, ?)",
            (task_id, kind, detail.strip(), _now_iso()),
        )
        rec_id = int(cur.lastrowid)
        row = conn.execute("SELECT * FROM approvals WHERE id = ?", (rec_id,)).fetchone()
    return dict(row)


def decide_approval(path: str | Path, approval_id: int, status: str) -> dict:
    if status not in {"approved", "rejected", "expired"}:
        raise DatabaseError(f"approval decision must be approved|rejected|expired, got {status!r}")
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT status FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        if row is None:
            raise DatabaseError(f"approval not found: {approval_id!r}")
        if row[0] != "pending":
            raise DatabaseError(f"approval {approval_id} is already {row[0]} — only pending approvals can be decided")
        conn.execute("UPDATE approvals SET status = ?, decided_at = ? WHERE id = ?", (status, _now_iso(), approval_id))
        row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    return dict(row)


def list_approvals(path: str | Path, status: str | None = None, limit: int = 100) -> list[dict]:
    init_db(path)
    with _connect(path) as conn:
        if status is not None:
            rows = conn.execute("SELECT * FROM approvals WHERE status = ? ORDER BY id DESC LIMIT ?", (status, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM approvals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- usage ledger (budget governor)


def record_usage(path: str | Path, day: str, tokens: int = 0, wall_clock_seconds: float = 0.0) -> dict:
    if tokens < 0 or wall_clock_seconds < 0:
        raise DatabaseError("usage must be non-negative")
    init_db(path)
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO usage (day, tokens, wall_clock_seconds) VALUES (?, ?, ?)"
            " ON CONFLICT(day) DO UPDATE SET tokens = tokens + excluded.tokens,"
            " wall_clock_seconds = wall_clock_seconds + excluded.wall_clock_seconds",
            (day, int(tokens), float(wall_clock_seconds)),
        )
    return get_usage(path, day)


def get_usage(path: str | Path, day: str) -> dict:
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM usage WHERE day = ?", (day,)).fetchone()
    return dict(row) if row else {"day": day, "tokens": 0, "wall_clock_seconds": 0.0}


def list_stages(path: str | Path, task_id: str) -> list[dict]:
    """Stage rows for one task, oldest first (§5 durable record; transcript is the streaming audit trail)."""
    get_task(path, task_id)  # raises if the task does not exist
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT * FROM stages WHERE task_id = ? ORDER BY id ASC", (task_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def list_verdicts(path: str | Path, task_id: str) -> list[dict]:
    """Verdict rows for one task, oldest first. Issues are parsed back to a list of strings."""
    get_task(path, task_id)  # raises if the task does not exist
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT * FROM verdicts WHERE task_id = ? ORDER BY id ASC", (task_id,)
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            issues = json.loads(d.get("issues") or "[]")
            d["issues"] = [str(i) for i in issues] if isinstance(issues, list) else []
        except json.JSONDecodeError:
            d["issues"] = []
        out.append(d)
    return out
