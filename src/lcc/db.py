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
-- group-chat pivot tables (channels / messages / participants / model_state)
CREATE TABLE IF NOT EXISTS channels (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,                           -- global | dm | group | thread
    parent_channel_id TEXT,                       -- thread forks point at their parent
    members TEXT NOT NULL DEFAULT '[]',           -- JSON array of participant names
    default_responder TEXT NOT NULL DEFAULT 'triage',  -- triage | <participant name> | none
    mention_policy TEXT NOT NULL DEFAULT 'allow',      -- allow | deny | quiet-hours
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES channels(id),
    parent_message_id TEXT,                       -- reply-to
    author TEXT NOT NULL,                         -- participant name
    kind TEXT NOT NULL,                            -- user | model | system | mention_request | mention_response | triage_decision | error | budget_block
    body TEXT NOT NULL,
    token_count INTEGER,
    hop INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    meta_json TEXT
);
CREATE TABLE IF NOT EXISTS participants (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL,                           -- human | model
    model_key TEXT,
    color TEXT,
    persona TEXT,
    role TEXT NOT NULL DEFAULT 'default',         -- default | triage
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS model_state (
    model_key TEXT PRIMARY KEY,
    load_state TEXT NOT NULL DEFAULT 'idle',      -- loaded | idle | ejected
    context_budget INTEGER,
    pinned INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_channel_created ON messages(channel_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_author ON messages(author);
CREATE INDEX IF NOT EXISTS idx_channels_parent ON channels(parent_channel_id);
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


# ---------------------------------------------------------------- group-chat pivot tables

VALID_CHANNEL_KINDS = {"global", "dm", "group", "thread"}
VALID_MESSAGE_KINDS = {"user", "model", "system", "mention_request", "mention_response",
                      "triage_decision", "error", "budget_block"}
VALID_PARTICIPANT_KINDS = {"human", "model"}
VALID_PARTICIPANT_ROLES = {"default", "triage"}
VALID_LOAD_STATES = {"loaded", "idle", "ejected"}
VALID_MENTION_POLICIES = {"allow", "deny", "quiet-hours"}


def _channel_dict(row) -> dict:
    d = dict(row)
    try:
        d["members"] = json.loads(d.get("members") or "[]")
    except json.JSONDecodeError:
        d["members"] = []
    return d


def _message_dict(row) -> dict:
    d = dict(row)
    try:
        d["meta"] = json.loads(d.pop("meta_json") or "{}")
    except json.JSONDecodeError:
        d["meta"] = {}
    return d


def _participant_dict(row) -> dict:
    return dict(row)


def _model_state_dict(row) -> dict:
    d = dict(row)
    d["pinned"] = bool(d.get("pinned"))
    return d


def ensure_global_channel(path: str | Path) -> dict:
    """Ensure the global '# general' channel exists (the everyone-is-in-here chat)."""
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM channels WHERE kind = 'global'").fetchone()
        if row is None:
            channel_id = uuid.uuid4().hex[:12]
            conn.execute(
                "INSERT INTO channels (id, name, kind, parent_channel_id, members, default_responder, mention_policy, created_at)"
                " VALUES (?, 'general', 'global', NULL, '[]', 'triage', 'allow', ?)",
                (channel_id, _now_iso()),
            )
            row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    return _channel_dict(row)


def create_channel(path: str | Path, name: str, kind: str, members: list[str] | None = None,
                   parent_channel_id: str | None = None, default_responder: str = "triage",
                   mention_policy: str = "allow") -> dict:
    if not isinstance(name, str) or not name.strip():
        raise DatabaseError(f"name must be a non-empty string, got {name!r}")
    if kind not in VALID_CHANNEL_KINDS:
        raise DatabaseError(f"kind must be one of {sorted(VALID_CHANNEL_KINDS)}, got {kind!r}")
    if kind == "global":
        raise DatabaseError("global channels are created by ensure_global_channel, not create_channel")
    if mention_policy not in VALID_MENTION_POLICIES:
        raise DatabaseError(f"mention_policy must be one of {sorted(VALID_MENTION_POLICIES)}, got {mention_policy!r}")
    if parent_channel_id is not None:
        get_channel(path, parent_channel_id)  # raises if the parent does not exist
    members = list(members or [])
    if not all(isinstance(m, str) and m.strip() for m in members):
        raise DatabaseError("members must be a list of non-empty participant names")
    if kind == "thread" and parent_channel_id is None:
        raise DatabaseError("thread channels require a parent_channel_id")
    init_db(path)
    channel_id = uuid.uuid4().hex[:12]
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO channels (id, name, kind, parent_channel_id, members, default_responder, mention_policy, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (channel_id, name.strip(), kind, parent_channel_id, json.dumps(members), default_responder,
             mention_policy, _now_iso()),
        )
        row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    return _channel_dict(row)


def get_channel(path: str | Path, channel_id: str) -> dict:
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    if row is None:
        raise DatabaseError(f"channel not found: {channel_id!r}")
    return _channel_dict(row)


def list_channels(path: str | Path) -> list[dict]:
    init_db(path)
    with _connect(path) as conn:
        rows = conn.execute("SELECT * FROM channels ORDER BY created_at ASC").fetchall()
    return [_channel_dict(r) for r in rows]


def update_channel(path: str | Path, channel_id: str, **fields) -> dict:
    """Update a channel's mutable fields. Raises DatabaseError on unknown fields or unknown channel."""
    init_db(path)
    allowed = {"name", "members", "default_responder", "mention_policy"}
    unknown = set(fields) - allowed
    if unknown:
        raise DatabaseError(f"unknown channel fields: {sorted(unknown)}")
    get_channel(path, channel_id)
    sets = []
    values = []
    for k, v in fields.items():
        if k == "members":
            if not isinstance(v, list) or not all(isinstance(m, str) and m.strip() for m in v):
                raise DatabaseError("members must be a list of non-empty participant names")
            v = json.dumps(v)
        if k == "mention_policy" and v not in VALID_MENTION_POLICIES:
            raise DatabaseError(f"mention_policy must be one of {sorted(VALID_MENTION_POLICIES)}, got {v!r}")
        if k == "name" and (not isinstance(v, str) or not v.strip()):
            raise DatabaseError(f"name must be a non-empty string, got {v!r}")
        sets.append(f"{k} = ?")
        values.append(v)
    if not sets:
        return get_channel(path, channel_id)
    values.append(channel_id)
    with _connect(path) as conn:
        conn.execute(f"UPDATE channels SET {', '.join(sets)} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()
    return _channel_dict(row)


def delete_channel(path: str | Path, channel_id: str) -> None:
    init_db(path)
    channel = get_channel(path, channel_id)
    if channel["kind"] == "global":
        raise DatabaseError("the global channel cannot be deleted")
    # Threads point at their parent by id; deleting a parent would leave dangling
    # provenance. Require the human to delete (or reparent) the children first —
    # loud, never a silent cascade of data loss.
    children = [c for c in list_channels(path) if c.get("parent_channel_id") == channel_id]
    if children:
        names = ", ".join(f"#{c['name']}" for c in children)
        raise DatabaseError(
            f"channel {channel_id!r} has {len(children)} thread channel(s) ({names}); "
            "delete or reparent them before deleting the parent"
        )
    with _connect(path) as conn:
        conn.execute("DELETE FROM messages WHERE channel_id = ?", (channel_id,))
        conn.execute("DELETE FROM channels WHERE id = ?", (channel_id,))


def fork_channel(path: str | Path, parent_channel_id: str, name: str | None = None,
                 seed_message_id: str | None = None) -> dict:
    """Fork a parent channel into a child thread channel.

    The child channel inherits the parent's members and mention policy, and records the
    fork provenance as a system message in the child channel (auditability).
    """
    parent = get_channel(path, parent_channel_id)
    if seed_message_id is not None:
        msg = get_message(path, seed_message_id)
        if msg["channel_id"] != parent_channel_id:
            raise DatabaseError(f"seed message {seed_message_id!r} is not in channel {parent_channel_id!r}")
    child = create_channel(
        path,
        name=name or f"fork-{uuid.uuid4().hex[:6]}",
        kind="thread",
        members=list(parent["members"]),
        parent_channel_id=parent_channel_id,
        default_responder=parent["default_responder"],
        mention_policy=parent["mention_policy"],
    )
    body = f"forked from #{parent['name']}"
    if seed_message_id:
        body += f" at message {seed_message_id}"
    add_message(path, child["id"], author="system", kind="system", body=body,
                meta={"forked_from": parent_channel_id, "seed_message_id": seed_message_id})
    return get_channel(path, child["id"])


def add_message(path: str | Path, channel_id: str, author: str, kind: str, body: str,
                parent_message_id: str | None = None, token_count: int | None = None,
                hop: int = 0, meta: dict | None = None) -> dict:
    if kind not in VALID_MESSAGE_KINDS:
        raise DatabaseError(f"kind must be one of {sorted(VALID_MESSAGE_KINDS)}, got {kind!r}")
    if not isinstance(author, str) or not author.strip():
        raise DatabaseError(f"author must be a non-empty string, got {author!r}")
    if not isinstance(body, str) or not body.strip():
        raise DatabaseError(f"body must be a non-empty string, got {body!r}")
    if hop < 0:
        raise DatabaseError(f"hop must be >= 0, got {hop!r}")
    get_channel(path, channel_id)  # raises if the channel does not exist
    if parent_message_id is not None:
        parent = get_message(path, parent_message_id)
        if parent["channel_id"] != channel_id:
            raise DatabaseError(f"parent message {parent_message_id!r} is not in channel {channel_id!r}")
    message_id = uuid.uuid4().hex[:12]
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO messages (id, channel_id, parent_message_id, author, kind, body, token_count, hop, created_at, meta_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (message_id, channel_id, parent_message_id, author.strip(), kind, body, token_count,
             int(hop), _now_iso(), json.dumps(meta or {})),
        )
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    return _message_dict(row)


def get_message(path: str | Path, message_id: str) -> dict:
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    if row is None:
        raise DatabaseError(f"message not found: {message_id!r}")
    return _message_dict(row)


def list_messages(path: str | Path, channel_id: str, after: str | None = None,
                  limit: int = 200) -> list[dict]:
    get_channel(path, channel_id)  # raises if the channel does not exist
    init_db(path)
    with _connect(path) as conn:
        if after is not None:
            rows = conn.execute(
                "SELECT * FROM messages WHERE channel_id = ? AND created_at > ? ORDER BY created_at ASC LIMIT ?",
                (channel_id, after, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM messages WHERE channel_id = ? ORDER BY created_at ASC LIMIT ?",
                (channel_id, limit),
            ).fetchall()
    return [_message_dict(r) for r in rows]


def recent_messages(path: str | Path, channel_id: str, limit: int = 20) -> list[dict]:
    """Return the most recent `limit` messages in ascending (oldest→newest) order."""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise DatabaseError(f"limit must be a positive int, got {limit!r}")
    get_channel(path, channel_id)  # raises if the channel does not exist
    init_db(path)
    with _connect(path) as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE channel_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (channel_id, limit),
        ).fetchall()
    rows = list(reversed(rows))
    return [_message_dict(r) for r in rows]


def add_participant(path: str | Path, name: str, kind: str, model_key: str | None = None,
                    color: str | None = None, persona: str | None = None,
                    role: str = "default") -> dict:
    if not isinstance(name, str) or not name.strip():
        raise DatabaseError(f"name must be a non-empty string, got {name!r}")
    if kind not in VALID_PARTICIPANT_KINDS:
        raise DatabaseError(f"kind must be one of {sorted(VALID_PARTICIPANT_KINDS)}, got {kind!r}")
    if role not in VALID_PARTICIPANT_ROLES:
        raise DatabaseError(f"role must be one of {sorted(VALID_PARTICIPANT_ROLES)}, got {role!r}")
    if kind == "model" and (not isinstance(model_key, str) or not model_key.strip()):
        raise DatabaseError("model participants require a model_key")
    if role == "triage":
        init_db(path)
        with _connect(path) as conn:
            existing = conn.execute(
                "SELECT name FROM participants WHERE role = 'triage' AND name != ?",
                (name.strip(),),
            ).fetchone()
        if existing is not None:
            raise DatabaseError(
                f"only one triage participant is allowed; {existing['name']!r} is already triage"
            )
    init_db(path)
    with _connect(path) as conn:
        conn.execute(
            "INSERT INTO participants (name, kind, model_key, color, persona, role, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name.strip(), kind, model_key, color, persona, role, _now_iso()),
        )
        row = conn.execute("SELECT * FROM participants WHERE name = ?", (name.strip(),)).fetchone()
    return _participant_dict(row)


def get_participant(path: str | Path, name: str) -> dict:
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM participants WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise DatabaseError(f"participant not found: {name!r}")
    return _participant_dict(row)


def list_participants(path: str | Path) -> list[dict]:
    init_db(path)
    with _connect(path) as conn:
        rows = conn.execute("SELECT * FROM participants ORDER BY name ASC").fetchall()
    return [_participant_dict(r) for r in rows]


def update_participant(path: str | Path, name: str, **fields) -> dict:
    init_db(path)
    allowed = {"model_key", "color", "persona", "role"}
    unknown = set(fields) - allowed
    if unknown:
        raise DatabaseError(f"unknown participant fields: {sorted(unknown)}")
    get_participant(path, name)
    if "role" in fields and fields["role"] not in VALID_PARTICIPANT_ROLES:
        raise DatabaseError(f"role must be one of {sorted(VALID_PARTICIPANT_ROLES)}, got {fields['role']!r}")
    if fields.get("role") == "triage":
        with _connect(path) as conn:
            existing = conn.execute(
                "SELECT name FROM participants WHERE role = 'triage' AND name != ?", (name,)
            ).fetchone()
        if existing is not None:
            raise DatabaseError(
                f"only one triage participant is allowed; {existing['name']!r} is already triage"
            )
    sets = []
    values = []
    for k, v in fields.items():
        sets.append(f"{k} = ?")
        values.append(v)
    if not sets:
        return get_participant(path, name)
    values.append(name)
    with _connect(path) as conn:
        conn.execute(f"UPDATE participants SET {', '.join(sets)} WHERE name = ?", values)
        row = conn.execute("SELECT * FROM participants WHERE name = ?", (name,)).fetchone()
    return _participant_dict(row)


def set_model_state(path: str | Path, model_key: str, load_state: str | None = None,
                    context_budget: int | None = None, pinned: bool | None = None) -> dict:
    if not isinstance(model_key, str) or not model_key.strip():
        raise DatabaseError(f"model_key must be a non-empty string, got {model_key!r}")
    if load_state is not None and load_state not in VALID_LOAD_STATES:
        raise DatabaseError(f"load_state must be one of {sorted(VALID_LOAD_STATES)}, got {load_state!r}")
    if context_budget is not None and (not isinstance(context_budget, int) or context_budget <= 0):
        raise DatabaseError(f"context_budget must be a positive int, got {context_budget!r}")
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM model_state WHERE model_key = ?", (model_key,)).fetchone()
        current = dict(row) if row else {"model_key": model_key, "load_state": "idle", "context_budget": None, "pinned": 0}
        new = {
            "load_state": load_state if load_state is not None else current["load_state"],
            "context_budget": context_budget if context_budget is not None else current.get("context_budget"),
            "pinned": (1 if pinned else 0) if pinned is not None else (1 if current.get("pinned") else 0),
        }
        conn.execute(
            "INSERT INTO model_state (model_key, load_state, context_budget, pinned, updated_at) VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(model_key) DO UPDATE SET load_state = excluded.load_state,"
            " context_budget = excluded.context_budget, pinned = excluded.pinned, updated_at = excluded.updated_at",
            (model_key, new["load_state"], new["context_budget"], new["pinned"], _now_iso()),
        )
        row = conn.execute("SELECT * FROM model_state WHERE model_key = ?", (model_key,)).fetchone()
    return _model_state_dict(row)


def get_model_state(path: str | Path, model_key: str) -> dict:
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute("SELECT * FROM model_state WHERE model_key = ?", (model_key,)).fetchone()
    if row is None:
        raise DatabaseError(f"model_state not found: {model_key!r}")
    return _model_state_dict(row)


def list_model_state(path: str | Path) -> list[dict]:
    init_db(path)
    with _connect(path) as conn:
        rows = conn.execute("SELECT * FROM model_state ORDER BY model_key ASC").fetchall()
    return [_model_state_dict(r) for r in rows]
