"""CLI — headless entry point for CodeCrewAgent.

Commands:
  run          run one task through the director loop
  serve        start the inbox web UI (127.0.0.1 only)
  event        drop a trigger event (git_hook | file_watch | sweep | manual)
  ingest       process pending trigger events into tasks (tier-aware)
  sweep        scan a repo for sweep-worthy signals and emit an event
  install-hooks  install CodeCrewAgent git hooks in a repo
  bakeoff      measure model reliability per role (the AutoDnD lesson, automated)
  digest       write today's morning digest
  lessons / recommendations / outcomes / tiers   learning-layer inspection
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .client import LMStudioClient, ClientError
from .config import load_config, ConfigError
from . import db as codecrew_db


def _paths(args) -> tuple[Path, Path]:
    db_path = Path(args.db).expanduser()
    transcript_dir = Path(args.transcripts).expanduser()
    transcript_dir.mkdir(parents=True, exist_ok=True)
    return db_path, transcript_dir


def _make_call_model(args, config):
    """(model, system, user) -> (content, tokens). Raises honestly if LM Studio is down."""
    client = LMStudioClient(base_url=args.base_url, timeout=args.timeout)
    role_max_tokens = {}

    def call_model(model: str, system: str, user: str) -> tuple[str, int]:
        try:
            role_cfg = config.role_for_model(model)
        except ConfigError:
            role_cfg = None
        max_tokens = role_cfg.max_tokens if role_cfg else 4000
        return client.chat_with_usage(model, system, user, max_tokens=max_tokens)

    return call_model


def cmd_run(args) -> int:
    from .orchestrator import Orchestrator, OrchestratorError
    config = load_config(args.config)
    db_path, transcript_dir = _paths(args)
    orch = Orchestrator(config, db_path, transcript_dir, call_model=_make_call_model(args, config))
    try:
        task = orch.submit(args.goal, args.repo, args.constraints or "", source="cli")
    except OrchestratorError as exc:
        print(f"intake blocked: {exc}", file=sys.stderr)
        return 2
    print(f"task {task['id']} created — running director loop…")
    outcome = orch.run_task(task["id"])
    print(json.dumps(outcome.__dict__, indent=2))
    return 0 if outcome.status == "complete" else 4


def cmd_smoke(args) -> int:
    """Live smoke: one director call against LM Studio + full action-schema validation.

    This is the Phase 2 exit-criterion check from the development plan: a real model call
    through the real client, parsed into a real DirectorAction. No worktree, no workers,
    no extra memory needed (the director model is already resident).
    """
    from .client import LMStudioClient
    from .director import DIRECTOR_SYSTEM_PROMPT
    from .schemas import DirectorAction, SchemaError, parse_json_object
    config = load_config(args.config)
    client = LMStudioClient(base_url=args.base_url, timeout=args.timeout)
    role = config.role("director")
    user = (
        f"Task goal: {args.goal}\n\n"
        "Repo context:\n(smoke test — no repo listing provided)\n\n"
        "Choose your next action. Respond with exactly one JSON object."
    )
    try:
        content, tokens = client.chat_with_usage(role.model, DIRECTOR_SYSTEM_PROMPT, user, max_tokens=role.max_tokens)
    except ClientError as exc:
        print(f"smoke FAILED: LM Studio call error: {exc}", file=sys.stderr)
        return 3
    print(f"director call OK ({role.model}): {tokens} tokens used")
    try:
        action = DirectorAction.from_dict(parse_json_object(content))
    except SchemaError as exc:
        print(f"smoke FAILED: action did not validate: {exc}", file=sys.stderr)
        print(f"raw output (first 500 chars): {content[:500]}", file=sys.stderr)
        return 4
    print(f"action validated: {action.action}")
    if action.action == "escalate":
        print(f"director escalated: {action.reason}")
    return 0


def cmd_serve(args) -> int:
    import uvicorn
    from .orchestrator import Orchestrator
    config = load_config(args.config)
    db_path, transcript_dir = _paths(args)
    call_model = None
    try:
        call_model = _make_call_model(args, config)
    except Exception as exc:
        print(f"warning: model client unavailable ({exc}) — serve starts, intake will fail honestly", file=sys.stderr)
    orch = Orchestrator(config, db_path, transcript_dir, call_model=call_model)
    from .webapp import create_app
    static_dir = Path(__file__).resolve().parent.parent.parent / "web" / "static"
    app = create_app(config, db_path, transcript_dir, static_dir=static_dir if static_dir.is_dir() else None, orchestrator=orch)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def cmd_event(args) -> int:
    from .triggers import TriggerEvent, emit_event_file
    event = TriggerEvent.from_dict({"kind": args.kind, "repo_path": args.repo, "payload": json.loads(args.payload or "{}")})
    path = emit_event_file(args.events_dir, event)
    print(f"event written: {path}")
    return 0


def cmd_ingest(args) -> int:
    from .triggers import ingest_events
    from .orchestrator import Orchestrator, OrchestratorError
    config = load_config(args.config)
    db_path, _ = _paths(args)
    call_model = None
    try:
        call_model = _make_call_model(args, config)
    except Exception:
        pass
    orch = Orchestrator(config, db_path, Path(args.transcripts).expanduser(), call_model=call_model)
    processed = []

    def handler(event):
        rec = codecrew_db.add_event(db_path, event.kind, event.repo_path, event.payload)
        tier = codecrew_db.get_repo_tier(db_path, event.repo_path)["tier"]
        if tier == "observe":
            codecrew_db.update_event_status(db_path, rec["id"], "ignored")
            processed.append((rec["id"], "ignored (observe tier)"))
            return
        if not event.payload.get("goal"):
            codecrew_db.update_event_status(db_path, rec["id"], "blocked")
            processed.append((rec["id"], "blocked (no goal in payload)"))
            return
        try:
            task = orch.submit(event.payload["goal"], event.repo_path, event.payload.get("constraints", ""), source=f"trigger:{event.kind}")
            codecrew_db.update_event_status(db_path, rec["id"], "queued", task["id"])
            processed.append((rec["id"], f"queued task {task['id']}"))
            if args.auto_run:
                outcome = orch.run_task(task["id"])
                processed.append((task["id"], f"task {outcome.status}"))
        except OrchestratorError as exc:
            codecrew_db.update_event_status(db_path, rec["id"], "blocked")
            processed.append((rec["id"], f"blocked: {exc}"))

    consumed = ingest_events(args.events_dir, handler)
    print(f"consumed {len(consumed)} event file(s); outcomes: {processed or '—'}")
    return 0


def cmd_sweep(args) -> int:
    from .triggers import sweep_repo, TriggerEvent, emit_event_file
    result = sweep_repo(args.repo, test_command=args.test_command or "")
    print(json.dumps({k: v for k, v in result.items() if k != "todos"}, indent=2))
    if args.emit:
        event = TriggerEvent.from_dict({
            "kind": "sweep",
            "repo_path": str(Path(args.repo).expanduser().resolve()),
            "payload": {"goal": args.goal or "nightly sweep: address failing tests and stale markers",
                        "sweep": {k: result[k] for k in ("is_git", "test_exit", "todo_count", "dirty_files")}},
        })
        path = emit_event_file(args.events_dir, event)
        print(f"sweep event written: {path}")
    return 0


def cmd_install_hooks(args) -> int:
    from .triggers import install_git_hooks, TriggerError
    try:
        paths = install_git_hooks(args.repo, args.events_dir)
    except TriggerError as exc:
        print(f"hook install failed: {exc}", file=sys.stderr)
        return 2
    print("installed hooks:\n  " + "\n  ".join(paths))
    return 0


def cmd_bakeoff(args) -> int:
    from .bakeoff import run_bakeoff, write_report
    client = LMStudioClient(base_url=args.base_url, timeout=args.timeout)

    def call_model(model: str, system: str, user: str) -> tuple[str, int]:
        return client.chat_with_usage(model, system, user, max_tokens=args.max_tokens)

    prompts = []
    for line in Path(args.prompts).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        role, _, text = line.partition("\t")
        prompts.append((role.strip() or "worker", text))
    if not prompts:
        print("no prompts found (format: role<TAB>prompt per line)", file=sys.stderr)
        return 2
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    print(f"bake-off: {len(models)} model(s) × {len(prompts)} prompt(s)…")
    report = run_bakeoff(call_model, models, prompts)
    out = write_report(report, args.out)
    print(report.to_markdown())
    print(f"report written: {out}")
    return 0


def cmd_digest(args) -> int:
    from .digest import write_digest
    path = write_digest(args.db, Path(args.digest_dir).expanduser(), day=args.day)
    print(path)
    return 0


def _print_rows(rows: list[dict], title: str) -> int:
    print(f"== {title} ({len(rows)}) ==")
    for r in rows:
        print(json.dumps(r, ensure_ascii=False)[:400])
    return 0


def cmd_lessons(args) -> int:
    return _print_rows(codecrew_db.list_lessons(args.db, limit=args.limit, task_type=args.task_type), "lessons")


def cmd_recommendations(args) -> int:
    return _print_rows(codecrew_db.list_recommendations(args.db, status=args.status, limit=args.limit), "recommendations")


def cmd_outcomes(args) -> int:
    from .learning import list_outcomes
    return _print_rows(list_outcomes(args.db, limit=args.limit), "outcomes")


def cmd_tiers(args) -> int:
    if args.repo and args.tier:
        print(json.dumps(codecrew_db.set_repo_tier(args.db, args.repo, args.tier), indent=2))
        return 0
    return _print_rows(codecrew_db.list_repo_tiers(args.db), "repo tiers")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="codecrew", description="CodeCrewAgent — director-driven coding crew over local LM Studio")
    p.add_argument("--config", default=str(Path(__file__).resolve().parent.parent.parent / "config" / "models.yaml"))
    p.add_argument("--db", default=str(Path(__file__).resolve().parent.parent.parent / "data" / "codecrew.db"))
    p.add_argument("--transcripts", default=str(Path(__file__).resolve().parent.parent.parent / "data" / "transcripts"))
    p.add_argument("--events-dir", default=str(Path(__file__).resolve().parent.parent.parent / "data" / "events"))
    p.add_argument("--base-url", default="http://127.0.0.1:1234/v1")
    p.add_argument("--timeout", type=float, default=180.0)
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="run one task through the director loop")
    r.add_argument("goal")
    r.add_argument("--repo", required=True)
    r.add_argument("--constraints", default="")
    r.set_defaults(fn=cmd_run)

    s = sub.add_parser("serve", help="start the inbox web UI")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    s.set_defaults(fn=cmd_serve)

    sm = sub.add_parser("smoke", help="live smoke: one director call + schema validation")
    sm.add_argument("--goal", default="reply with a single done action summarizing the smoke test")
    sm.set_defaults(fn=cmd_smoke)

    e = sub.add_parser("event", help="drop a trigger event")
    e.add_argument("--kind", required=True, choices=["git_hook", "file_watch", "sweep", "manual"])
    e.add_argument("--repo", required=True)
    e.add_argument("--payload", default="{}")
    e.set_defaults(fn=cmd_event)

    i = sub.add_parser("ingest", help="process trigger events into tasks (tier-aware)")
    i.add_argument("--auto-run", action="store_true", help="run queued tasks immediately")
    i.set_defaults(fn=cmd_ingest)

    sw = sub.add_parser("sweep", help="scan a repo and optionally emit a sweep event")
    sw.add_argument("--repo", required=True)
    sw.add_argument("--test-command", default="")
    sw.add_argument("--goal", default="")
    sw.add_argument("--emit", action="store_true")
    sw.set_defaults(fn=cmd_sweep)

    ih = sub.add_parser("install-hooks", help="install git hooks in a repo")
    ih.add_argument("--repo", required=True)
    ih.set_defaults(fn=cmd_install_hooks)

    b = sub.add_parser("bakeoff", help="measure model reliability per role")
    b.add_argument("--models", required=True, help="comma-separated model ids")
    b.add_argument("--prompts", required=True, help="file with role<TAB>prompt lines")
    b.add_argument("--out", default=str(Path(__file__).resolve().parent.parent.parent / "data" / "bakeoff-report.md"))
    b.add_argument("--max-tokens", type=int, default=4000)
    b.set_defaults(fn=cmd_bakeoff)

    d = sub.add_parser("digest", help="write the morning digest")
    d.add_argument("--day", default=None)
    d.add_argument("--digest-dir", default=str(Path(__file__).resolve().parent.parent.parent / "data" / "digests"))
    d.set_defaults(fn=cmd_digest)

    l = sub.add_parser("lessons", help="list lessons")
    l.add_argument("--task-type", default=None)
    l.add_argument("--limit", type=int, default=20)
    l.set_defaults(fn=cmd_lessons)

    rec = sub.add_parser("recommendations", help="list learning recommendations")
    rec.add_argument("--status", default=None)
    rec.add_argument("--limit", type=int, default=50)
    rec.set_defaults(fn=cmd_recommendations)

    o = sub.add_parser("outcomes", help="list outcome scores")
    o.add_argument("--limit", type=int, default=20)
    o.set_defaults(fn=cmd_outcomes)

    t = sub.add_parser("tiers", help="list or set repo autonomy tiers")
    t.add_argument("--repo", default=None)
    t.add_argument("--tier", default=None, choices=["observe", "suggest", "act_on_branch", "act_and_merge"])
    t.set_defaults(fn=cmd_tiers)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except ClientError as exc:
        print(f"LM Studio error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())