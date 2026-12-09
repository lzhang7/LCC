"""Web app — the inbox-first control surface (CodeCrewAgent UI).

Three views, one page, no build step (the pattern that has worked in every prior project):
- Inbox/Triage: task queue + pending approvals + trigger events — the human's decision surface.
- Task view: timeline of transcript events for one task (SSE-streamed live).
- Fleet view: resource headroom, per-role success rates, lessons, recommendations.

Served on 127.0.0.1 only. Nothing leaves the machine.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import db as codecrew_db
from . import resource as resource_mod
from . import learning as learning_mod
from .config import AppConfig


# Request models live at module scope on purpose: with `from __future__ import annotations`,
# FastAPI resolves annotations by name from the module globals — locally-defined BaseModel
# classes would fail resolution and be treated as query parameters (422s).
class IntakeRequest(BaseModel):
    goal: str
    repo_path: str
    constraints: str = ""


class DecisionRequest(BaseModel):
    status: str  # approved | rejected


class TierRequest(BaseModel):
    repo_path: str
    tier: str


def create_app(config: AppConfig, db_path: str | Path, transcript_dir: str | Path,
               static_dir: str | Path | None = None, orchestrator: Any = None) -> FastAPI:
    app = FastAPI(title="CodeCrewAgent")
    db_path = Path(db_path)
    transcript_dir = Path(transcript_dir)
    codecrew_db.init_db(db_path)
    transcript_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- inbox

    @app.get("/api/inbox")
    def inbox() -> dict:
        """The triage surface: recent tasks, pending approvals, pending events, recommendations."""
        tasks = _list_tasks(db_path, limit=100)
        approvals = codecrew_db.list_approvals(db_path, status="pending")
        events = codecrew_db.list_events(db_path, status="pending")
        recs = codecrew_db.list_recommendations(db_path, status="pending")
        return {"tasks": tasks, "approvals": approvals, "events": events, "recommendations": recs}

    def _list_tasks(path: Path, limit: int = 100) -> list[dict]:
        import sqlite3, contextlib
        with contextlib.closing(sqlite3.connect(str(path))) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    @app.post("/api/tasks")
    def submit_task(req: IntakeRequest) -> dict:
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="orchestrator not configured")
        try:
            task = orchestrator.submit(req.goal, req.repo_path, req.constraints, source="human")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return task

    @app.get("/api/tasks/stream")
    async def stream_all() -> StreamingResponse:
        """SSE stream: tails every task transcript as entries land. Poll-based (simple, robust)."""
        async def gen():
            offsets: dict[str, int] = {}
            while True:
                try:
                    for path in sorted(transcript_dir.glob("*.jsonl")):
                        task_id = path.stem
                        start = offsets.get(task_id, 0)
                        lines = path.read_text(encoding="utf-8").splitlines()
                        if len(lines) > start:
                            offsets[task_id] = len(lines)
                            for line in lines[start:]:
                                if line.strip():
                                    yield f"event: transcript\ndata: {json.dumps({'task_id': task_id, 'entry': json.loads(line)})}\n\n"
                    yield f"event: heartbeat\ndata: {json.dumps({'offsets': offsets})}\n\n"
                except Exception as exc:
                    yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
                await asyncio.sleep(1.0)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/api/tasks/{task_id}")
    def task_detail(task_id: str) -> dict:
        try:
            task = codecrew_db.get_task(db_path, task_id)
        except codecrew_db.DatabaseError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        task["stages"] = codecrew_db.list_stages(db_path, task_id)
        task["verdicts"] = codecrew_db.list_verdicts(db_path, task_id)
        task["transcript"] = _read_transcript(transcript_dir / f"{task_id}.jsonl")
        return task

    def _read_transcript(path: Path, offset: int = 0) -> list[dict]:
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [json.loads(l) for l in lines[offset:] if l.strip()]

    @app.get("/api/tasks/{task_id}/transcript")
    def task_transcript(task_id: str, offset: int = 0) -> dict:
        offset = max(0, offset)  # negative offsets would slice from the end via Python semantics
        path = transcript_dir / f"{task_id}.jsonl"
        if not path.exists():
            raise HTTPException(status_code=404, detail=f"no transcript for task {task_id!r}")
        entries = _read_transcript(path)
        return {"offset": offset, "entries": entries[offset:], "next_offset": offset + len(entries)}

    # ---------------------------------------------------------------- approvals & tiers

    @app.post("/api/approvals/{approval_id}/decide")
    def decide(approval_id: int, req: DecisionRequest) -> dict:
        try:
            return codecrew_db.decide_approval(db_path, approval_id, req.status)
        except codecrew_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/tiers")
    def tiers() -> list[dict]:
        return codecrew_db.list_repo_tiers(db_path)

    @app.post("/api/tiers")
    def set_tier(req: TierRequest) -> dict:
        try:
            return codecrew_db.set_repo_tier(db_path, req.repo_path, req.tier)
        except codecrew_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ---------------------------------------------------------------- fleet

    @app.get("/api/fleet")
    def fleet() -> dict:
        """Resource headroom + learning insights. Never raises for a missing LM Studio."""
        out: dict[str, Any] = {"lmstudio": None, "memory": None, "role_rates": {}, "lessons": [], "usage_today": None}
        try:
            from .preflight import check_lmstudio
            out["lmstudio"] = check_lmstudio()
        except Exception as exc:
            out["lmstudio"] = {"reachable": False, "error": str(exc)}
        try:
            snap = resource_mod.collect_memory()
            out["memory"] = {
                "free_gb": round(snap.pages_free_gb, 2),
                "physical_bytes": snap.physical_bytes,
                "swap_used_mb": snap.swap_used_mb,
                "llama_rss_bytes": snap.llama_rss_bytes,
                "ceiling_gb": config.resource.hard_memory_ceiling_gb,
            }
        except Exception as exc:
            out["memory"] = {"error": str(exc)}
        try:
            out["role_rates"] = learning_mod.role_pass_rates(db_path)
            out["lessons"] = codecrew_db.list_lessons(db_path, limit=10)
            out["usage_today"] = codecrew_db.get_usage(db_path, _today())
        except Exception as exc:
            out["learning_error"] = str(exc)
        return out

    @app.get("/api/health")
    def health() -> dict:
        from .preflight import check_lmstudio
        status = check_lmstudio()
        return {"ok": True, "lmstudio": status}

    # ---------------------------------------------------------------- static UI

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        index_path = Path(static_dir) / "index.html" if static_dir else None
        if index_path and index_path.exists():
            return index_path.read_text(encoding="utf-8")
        return "<html><body><h1>CodeCrewAgent</h1><p>static UI not found</p></body></html>"

    if static_dir and Path(static_dir).is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    return app


def _today() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).date().isoformat()