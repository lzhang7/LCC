"""Web app — the inbox-first control surface (LCC UI).

Four views, one page, no build step (the pattern that has worked in every prior project):
- Inbox/Triage: task queue + pending approvals + trigger events — the human's decision surface.
- Task view: timeline of transcript events for one task (SSE-streamed live).
- Fleet view: resource headroom, per-role success rates, lessons, recommendations.
- Chat (G1/G2/G3): the group-chat transcript — @-mention fan-out, Triage routing,
  channel-aware routing (per-channel default responder + member scoping), reply
  threading, thread fork / merge-back, SSE tail.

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

from . import db as lcc_db
from . import resource as resource_mod
from . import learning as learning_mod
from . import chat as chat_mod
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


class ChannelCreateRequest(BaseModel):
    name: str
    kind: str = "group"
    members: list[str] = []


class ChannelUpdateRequest(BaseModel):
    name: str | None = None
    members: list[str] | None = None
    default_responder: str | None = None   # "none" | "triage" | participant name | model key
    mention_policy: str | None = None      # allow | deny | quiet-hours (enforced in G4)


class ForkRequest(BaseModel):
    name: str | None = None
    seed_message_id: str | None = None


class MergeRequest(BaseModel):
    body: str


class MessageCreateRequest(BaseModel):
    body: str
    parent_id: str | None = None
    model: str | None = None


class ModelLoadRequest(BaseModel):
    model: str
    context_length: int = 32768


class ModelUnloadRequest(BaseModel):
    instance_id: str


class ParticipantCreateRequest(BaseModel):
    name: str
    kind: str = "model"          # human | model
    model_key: str | None = None
    role: str = "default"        # default | triage
    persona: str | None = None
    color: str | None = None


def create_app(config: AppConfig, db_path: str | Path, transcript_dir: str | Path,
               static_dir: str | Path | None = None, orchestrator: Any = None) -> FastAPI:
    app = FastAPI(title="LCC")
    db_path = Path(db_path)
    transcript_dir = Path(transcript_dir)
    lcc_db.init_db(db_path)
    lcc_db.ensure_global_channel(db_path)  # the everyone-is-in-here chat exists by default
    try:
        # Seed the Triage participant from config (roles.triage) — idempotent; the first
        # designated triage wins and reassignment is a human decision.
        triage_cfg = config.role("triage")
        chat_mod.ensure_triage_participant(db_path, triage_cfg.model)
    except Exception:
        pass  # no triage role configured → unmentioned messages use the G1 responder path
    transcript_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- inbox

    @app.get("/api/inbox")
    def inbox() -> dict:
        """The triage surface: recent tasks, pending approvals, pending events, recommendations."""
        tasks = _list_tasks(db_path, limit=100)
        approvals = lcc_db.list_approvals(db_path, status="pending")
        events = lcc_db.list_events(db_path, status="pending")
        recs = lcc_db.list_recommendations(db_path, status="pending")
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
            task = lcc_db.get_task(db_path, task_id)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        task["stages"] = lcc_db.list_stages(db_path, task_id)
        task["verdicts"] = lcc_db.list_verdicts(db_path, task_id)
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
            return lcc_db.decide_approval(db_path, approval_id, req.status)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/tiers")
    def tiers() -> list[dict]:
        return lcc_db.list_repo_tiers(db_path)

    @app.post("/api/tiers")
    def set_tier(req: TierRequest) -> dict:
        try:
            return lcc_db.set_repo_tier(db_path, req.repo_path, req.tier)
        except lcc_db.DatabaseError as exc:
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
            out["lessons"] = lcc_db.list_lessons(db_path, limit=10)
            out["usage_today"] = lcc_db.get_usage(db_path, _today())
        except Exception as exc:
            out["learning_error"] = str(exc)
        return out

    @app.get("/api/health")
    def health() -> dict:
        from .preflight import check_lmstudio
        status = check_lmstudio()
        return {"ok": True, "lmstudio": status}

    # ---------------------------------------------------------------- global chat (G1)

    def _chat_model(req_model: str | None) -> str:
        """Default responder: the single loaded model, else the config director model."""
        if req_model:
            return req_model
        try:
            loaded = [m.key for m in resource_mod.fetch_models(_base_url()) if m.is_loaded]
            if len(loaded) == 1:
                return loaded[0]
        except Exception:
            pass
        try:
            return config.role("director").model
        except Exception:
            return "qwen/qwen4-35b-a3b"

    def _base_url() -> str:
        # Native LM Studio root (strip the OpenAI-compat /v1 suffix) — used for the
        # /api/v1 endpoints, which live on the native root.
        native = getattr(config, "base_url", None) or "http://127.0.0.1:1234"
        native = native.rstrip("/")
        if native.endswith("/v1"):
            native = native[: -len("/v1")]
        return native

    def _default_max_tokens(model_key: str) -> int:
        try:
            return config.role_for_model(model_key).max_tokens
        except Exception:
            return 4000

    def _default_context_length(model_key: str) -> int:
        try:
            return config.role_for_model(model_key).context_length
        except Exception:
            return 32768

    def _admission_gate(model_key: str) -> dict | None:
        """Resource-gate a dispatch target (G2).

        None = cannot assess (LM Studio unreachable) — the dispatch is then attempted and
        any failure surfaces as a visible error message. {"allowed": False, ...} = admission
        denied; the numbers ride along in the visible budget_block message.

        check_admission's contract (same as the orchestrator's gate): resident_models must be
        the LOADED models plus the requested model when it is not yet loaded — never the whole
        catalog. Passing the catalog would count every downloadably-available model as resident
        and fabricate ceiling/loaded-count numbers in the block message.
        """
        try:
            models = resource_mod.fetch_models(_base_url())
        except Exception:
            return None
        if any(m.key == model_key and m.is_loaded for m in models):
            return {"allowed": True, "reasons": ["already loaded"]}
        resident = [m for m in models if m.is_loaded]
        target = next((m for m in models if m.key == model_key), None)
        if target is not None and not target.is_loaded:
            # the requested model's catalog size + KV must count toward the ceiling
            resident.append(resource_mod.ModelInfo(key=model_key, size_bytes=target.size_bytes,
                                                  loaded_instances=[]))
        try:
            snap = resource_mod.collect_memory()
        except Exception:
            return None
        decision = resource_mod.check_admission(
            snapshot=snap,
            resident_models=resident,
            requested_model=model_key,
            context_length=_default_context_length(model_key),
            ceiling_gb=config.resource.hard_memory_ceiling_gb,
            max_loaded=config.resource.max_loaded_models,
            kv_bytes_per_token=config.resource.kv_bytes_per_token,
            swap_tolerance_mb=config.resource.swap_used_tolerance_mb,
        )
        return decision.to_dict()

    def _load_gate(model_key: str, context_length: int) -> None:
        """Loader for gated dispatches: explicit load via the LM Studio v1 API + state record.

        Idempotent: a model that is already resident is not re-loaded — LM Studio rejects
        a redundant load call (model_load_failed), and explicit loading is only needed for
        non-resident models.
        """
        try:
            models = resource_mod.fetch_models(_base_url())
            if any(m.key == model_key and m.is_loaded for m in models):
                return  # already resident — nothing to load
        except Exception:
            pass  # cannot assess; attempt the load and let any failure surface honestly
        resource_mod.load_model(_base_url(), model_key, context_length)
        try:
            lcc_db.set_model_state(db_path, model_key, load_state="loaded", context_budget=context_length)
        except lcc_db.DatabaseError:
            pass

    @app.get("/api/channels")
    def list_channels() -> list[dict]:
        return lcc_db.list_channels(db_path)

    @app.post("/api/channels")
    def create_channel(req: ChannelCreateRequest) -> dict:
        try:
            return lcc_db.create_channel(db_path, name=req.name, kind=req.kind, members=req.members)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/channels/{channel_id}")
    def get_channel(channel_id: str) -> dict:
        try:
            return lcc_db.get_channel(db_path, channel_id)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.patch("/api/channels/{channel_id}")
    def patch_channel(channel_id: str, req: ChannelUpdateRequest) -> dict:
        """Edit a channel's mutable fields (G3 member management / routing policy)."""
        try:
            lcc_db.get_channel(db_path, channel_id)  # 404 when unknown
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        fields: dict[str, Any] = {}
        if req.name is not None:
            fields["name"] = req.name
        if req.members is not None:
            fields["members"] = req.members
        if req.mention_policy is not None:
            fields["mention_policy"] = req.mention_policy
        if req.default_responder is not None:
            dr = req.default_responder.strip()
            if dr.lower() not in ("none", "triage"):
                # A named responder must resolve to exactly one registered participant
                # (by name or model key) — validated here so bad config is rejected
                # loudly at write time, not discovered at dispatch time.
                parts = lcc_db.list_participants(db_path)
                matches = [p for p in parts
                           if (p.get("name") or "").lower() == dr.lower()
                           or (p.get("model_key") or "").lower() == dr.lower()]
                if len(matches) != 1:
                    raise HTTPException(
                        status_code=400,
                        detail=f"default_responder {req.default_responder!r} is not 'none', 'triage', "
                               f"or exactly one registered participant")
            fields["default_responder"] = dr
        try:
            return lcc_db.update_channel(db_path, channel_id, **fields)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/channels/{channel_id}")
    def delete_channel_ep(channel_id: str) -> dict:
        try:
            lcc_db.delete_channel(db_path, channel_id)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "deleted": channel_id}

    @app.post("/api/channels/{channel_id}/fork")
    def fork_channel_ep(channel_id: str, req: ForkRequest) -> dict:
        """Fork a child thread channel seeded with a message (pivot plan §2.7)."""
        try:
            return lcc_db.fork_channel(db_path, channel_id, name=req.name,
                                       seed_message_id=req.seed_message_id)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/channels/{channel_id}/merge")
    def merge_channel_ep(channel_id: str, req: MergeRequest) -> dict:
        """Manual merge-back: post the human-authored summary into the parent channel.

        Only thread channels (parent_channel_id set) can be merged back — the human
        decides what propagates (pivot plan §2.7). A system marker lands in the child
        channel so the merge is auditable from both sides.
        """
        try:
            channel = lcc_db.get_channel(db_path, channel_id)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        parent_id = channel.get("parent_channel_id")
        if not parent_id:
            raise HTTPException(status_code=400,
                                detail=f"channel {channel_id!r} is not a thread — only thread channels merge back")
        summary = (req.body or "").strip()
        if not summary:
            raise HTTPException(status_code=400, detail="merge summary must be non-empty")
        try:
            parent = lcc_db.get_channel(db_path, parent_id)
            parent_msg = lcc_db.add_message(
                db_path, parent_id, author="User", kind="system", body=summary,
                meta={"merged_from": channel_id, "merged_from_name": channel["name"]})
            marker = lcc_db.add_message(
                db_path, channel_id, author="User", kind="system",
                body=f"merged back to #{parent['name']}",
                meta={"merged_to": parent_id})
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "parent_channel": parent_id, "parent_message": parent_msg,
                "marker": marker}

    @app.get("/api/channels/{channel_id}/messages")
    def list_channel_messages(channel_id: str, after: str | None = None, limit: int = 200) -> list[dict]:
        try:
            return lcc_db.list_messages(db_path, channel_id, after=after, limit=limit)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/participants")
    def list_participants() -> list[dict]:
        return lcc_db.list_participants(db_path)

    @app.post("/api/participants")
    def upsert_participant(req: ParticipantCreateRequest) -> dict:
        """Register or update a participant (alias/persona/role editing, pivot plan §5)."""
        if not req.name.strip():
            raise HTTPException(status_code=400, detail="name must be non-empty")
        try:
            existing = lcc_db.list_participants(db_path)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        known = next((p for p in existing if p["name"] == req.name.strip()), None)
        try:
            if known is None:
                return lcc_db.add_participant(db_path, name=req.name.strip(), kind=req.kind,
                                             model_key=req.model_key, role=req.role,
                                             persona=req.persona, color=req.color)
            fields = {k: v for k, v in {"model_key": req.model_key, "role": req.role,
                                        "persona": req.persona, "color": req.color}.items()
                      if v is not None}
            return lcc_db.update_participant(db_path, req.name.strip(), **fields)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/channels/{channel_id}/messages")
    def post_channel_message(channel_id: str, req: MessageCreateRequest) -> dict:
        try:
            channel = lcc_db.get_channel(db_path, channel_id)
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            # G2/G3 routing: @-mentions fan out concurrently through the resource gate;
            # unmentioned messages follow the channel's default_responder (triage | none |
            # named participant). parent_id threads the message under a reply target.
            result = chat_mod.dispatch_message(
                db_path, channel_id, req.body,
                fallback_model=_chat_model(req.model),
                gate=_admission_gate,
                loader=_load_gate,
                parent_id=req.parent_id,
            )
        except chat_mod.ChatError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except lcc_db.DatabaseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}") from exc
        tokens = sum((m.get("token_count") or 0) for m in result.replies)
        latency_ms = max(((m.get("meta") or {}).get("latency_ms") or 0) for m in result.replies) if result.replies else 0
        return {
            "channel": channel["id"],
            "mode": result.mode,
            "user_message": result.user_message,
            "replies": result.replies,
            "errors": result.errors,
            "blocked": result.blocked,
            "triage_decision": result.triage_decision,
            "model_message": result.replies[0] if result.replies else None,
            "error": result.errors[0]["body"] if result.errors else None,
            "tokens": tokens,
            "latency_ms": latency_ms,
        }

    @app.get("/api/models")
    def list_models() -> dict:
        """LM Studio v1 catalog + resident state + per-participant model_state."""
        out: dict[str, Any] = {"models": [], "model_state": lcc_db.list_model_state(db_path), "memory": None}
        try:
            models = resource_mod.fetch_models(_base_url())
            out["models"] = [
                {
                    "key": m.key,
                    "size_bytes": m.size_bytes,
                    "loaded": m.is_loaded,
                    "instances": [{"id": i.id, "engine": i.engine, "context_length": i.context_length} for i in m.loaded_instances],
                }
                for m in models
            ]
            out["loaded"] = [m.key for m in models if m.is_loaded]
        except Exception as exc:
            out["models"] = []
            out["loaded"] = []
            out["error"] = f"cannot reach LM Studio: {exc}"
        try:
            snap = resource_mod.collect_memory()
            out["memory"] = {
                "free_gb": round(snap.pages_free_gb, 2),
                "swap_used_mb": snap.swap_used_mb,
                "ceiling_gb": config.resource.hard_memory_ceiling_gb,
            }
        except Exception as exc:
            out["memory"] = {"error": str(exc)}
        return out

    @app.post("/api/models/load")
    def load_model(req: ModelLoadRequest) -> dict:
        if config.resource.hard_memory_ceiling_gb is not None:
            try:
                snap = resource_mod.collect_memory()
                if snap.pages_free_gb <= 0:
                    raise HTTPException(status_code=503, detail="no free memory — not loading")
            except HTTPException:
                raise
            except Exception as exc:
                raise HTTPException(status_code=500, detail=f"memory check failed: {exc}") from exc
        try:
            body = resource_mod.load_model(_base_url(), req.model, req.context_length)
        except resource_mod.ResourceError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        try:
            lcc_db.set_model_state(db_path, req.model, load_state="loaded", context_budget=req.context_length)
            state = lcc_db.get_model_state(db_path, req.model)
        except lcc_db.DatabaseError:
            state = None
        return {"ok": True, "load": body, "model_state": state}

    @app.post("/api/models/unload")
    def unload_model(req: ModelUnloadRequest) -> dict:
        try:
            body = resource_mod.unload_model(_base_url(), req.instance_id)
        except resource_mod.ResourceError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        try:
            lcc_db.set_model_state(db_path, req.instance_id, load_state="ejected")
        except lcc_db.DatabaseError:
            pass  # instance id is not always the model key; the unload already happened
        return {"ok": True, "unload": body, "model_state": None}

    @app.get("/api/stream")
    async def stream_all_channels() -> StreamingResponse:
        """SSE stream: poll all channels and tail new messages as they land."""
        async def gen():
            after: dict[str, str | None] = {}
            while True:
                try:
                    for ch in lcc_db.list_channels(db_path):
                        cid = ch["id"]
                        since = after.get(cid)
                        msgs = lcc_db.list_messages(db_path, cid, after=since, limit=50)
                        if msgs:
                            after[cid] = msgs[-1]["created_at"]
                            for m in msgs:
                                yield f"event: message\ndata: {json.dumps({'channel_id': cid, 'message': m})}\n\n"
                    yield f"event: heartbeat\ndata: {json.dumps({'channels': len(lcc_db.list_channels(db_path))})}\n\n"
                except Exception as exc:
                    yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
                await asyncio.sleep(1.0)
        return StreamingResponse(gen(), media_type="text/event-stream")

    # ---------------------------------------------------------------- static UI

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        index_path = Path(static_dir) / "index.html" if static_dir else None
        if index_path and index_path.exists():
            return index_path.read_text(encoding="utf-8")
        return "<html><body><h1>LCC</h1><p>static UI not found</p></body></html>"

    if static_dir and Path(static_dir).is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    return app


def _today() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).date().isoformat()