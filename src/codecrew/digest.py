"""Morning digest — the autonomy feature that makes always-on safe.

One markdown file per UTC day summarizing what the crew did overnight: tasks and outcomes,
pending approvals, learning recommendations, and new lessons. Generated from the same DB
the service writes to — no separate state. The digest is read over coffee; adjudication
happens in the inbox UI.
"""
from __future__ import annotations

import sqlite3
import contextlib
from datetime import datetime, timezone
from pathlib import Path


def _today_utc() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def build_digest(db_path: str | Path, day: str | None = None, *, recent_tasks: int = 50) -> str:
    """Render the digest markdown for a UTC day (default: today). Pure read — never raises for empty state."""
    day = day or _today_utc()
    db_path = Path(db_path)
    if not db_path.exists():
        return f"# CodeCrewAgent digest — {day}\n\nNo database yet ({db_path}). Nothing has run.\n"

    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        conn.row_factory = sqlite3.Row
        tasks = conn.execute(
            "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (recent_tasks,)
        ).fetchall()
        outcomes = conn.execute(
            "SELECT o.*, t.goal AS goal FROM outcomes o JOIN tasks t ON t.id = o.task_id "
            "WHERE o.created_at >= ? ORDER BY o.created_at ASC", (day,)
        ).fetchall()
        approvals = conn.execute("SELECT * FROM approvals WHERE status = 'pending' ORDER BY id").fetchall()
        recs = conn.execute("SELECT * FROM recommendations WHERE status = 'pending' ORDER BY id").fetchall()
        lessons = conn.execute("SELECT * FROM lessons WHERE created_at >= ? ORDER BY id", (day,)).fetchall()
        usage = conn.execute("SELECT * FROM usage WHERE day = ?", (day,)).fetchone()
        tiers = conn.execute("SELECT * FROM repos ORDER BY path").fetchall()

    lines = [f"# CodeCrewAgent digest — {day}", ""]

    # --- tasks
    lines.append(f"## Tasks ({len(tasks)} recent)")
    if not tasks:
        lines.append("- (none)")
    for t in tasks:
        d = dict(t)
        lines.append(f"- **{d['id']}** [{d['status']}] ({d.get('source', 'human')}) {d['goal'][:120]}")
    lines.append("")

    # --- budget
    lines.append("## Budget usage today")
    if usage:
        u = dict(usage)
        lines.append(f"- tokens: {u['tokens']} · wall clock: {u['wall_clock_seconds']:.0f}s")
    else:
        lines.append("- (no usage recorded)")
    lines.append("")

    # --- approvals
    lines.append(f"## Pending approvals ({len(approvals)})")
    if not approvals:
        lines.append("- (none — nothing is waiting on you)")
    for a in approvals:
        d = dict(a)
        lines.append(f"- #{d['id']} [{d['kind']}] task {d['task_id'] or '—'}: {d['detail'][:200]}")
    lines.append("")

    # --- learning
    lines.append(f"## Learning")
    lines.append(f"### Recommendations pending ({len(recs)})")
    if not recs:
        lines.append("- (none)")
    for r in recs:
        d = dict(r)
        lines.append(f"- #{d['id']} [{d['kind']}] role={d['role'] or '—'}: {d['detail'][:200]}")
    lines.append(f"### New lessons ({len(lessons)})")
    if not lessons:
        lines.append("- (none)")
    for l in lessons:
        d = dict(l)
        lines.append(f"- [{d['task_type']}] (conf {d['confidence']:.2f}) {d['lesson'][:200]}")
    lines.append("")

    # --- tiers
    lines.append("## Repo autonomy tiers")
    if not tiers:
        lines.append("- (no repos registered; default tier = suggest)")
    for t in tiers:
        d = dict(t)
        lines.append(f"- {d['path']}: **{d['tier']}**")
    lines.append("")

    # --- outcomes summary
    if outcomes:
        scores = [float(dict(o)["score"]) for o in outcomes]
        lines.append("## Outcome scores today")
        lines.append(f"- mean: {sum(scores)/len(scores):+.2f} over {len(scores)} stage outcome(s)")
        neg = [dict(o) for o in outcomes if float(dict(o)["score"]) < 0]
        for o in neg[:10]:
            lines.append(f"- negative: task {o['task_id']} stage {o['stage'] or '—'} score {o['score']:+.2f} — {o['goal'][:80]}")
        lines.append("")

    return "\n".join(lines) + "\n"


def write_digest(db_path: str | Path, digest_dir: str | Path, day: str | None = None) -> Path:
    """Build and write the digest to <digest_dir>/digest-<day>.md. Returns the path."""
    day = day or _today_utc()
    content = build_digest(db_path, day)
    out_dir = Path(digest_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"digest-{day}.md"
    path.write_text(content, encoding="utf-8")
    return path