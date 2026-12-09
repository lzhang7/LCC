# CodeCrewAgent — Development Plan

**Status:** Phase 0–1 complete (offline-verified). Live end-to-end run is the next exit criterion.
**Host:** Mac Studio (128 GB RAM) · **Runtime:** LM Studio (OpenAI-compatible, 127.0.0.1:1234)
**Goal:** An independent coding agent that produces and reviews its own code: a large reasoning
director plans and invokes smaller agents for focused/parallel/rubber-duck work when needed,
otherwise does the work itself. Localhost only.

---

## 1. What CodeCrewAgent is, and how it differs from CodeHost

CodeHost froze control flow into a fixed DAG (intake → plan → implement → test → review → fix).
That was the right first attempt, but it made the *pipeline* the product. CodeCrewAgent makes
the **director's judgment** the product:

| | CodeHost | CodeCrewAgent |
|---|---|---|
| Control flow | fixed state machine | director emits one JSON action per loop iteration; harness validates + executes |
| Delegation | implicit (stage = role) | explicit `delegate` / `fan_out` actions the director chooses |
| Parallelism | none (sequential stages) | `fan_out` → ThreadPoolExecutor; same-model workers share one loaded instance (~free parallelism) |
| Autonomy | global (gates off by default) | per-repo tiers: observe → suggest → act_on_branch → act_and_merge |
| Triggers | human only | git hooks, file-watch events, scheduled sweeps, morning digest |
| Budgets | per-task loops only | daily token + wall-clock governor across all tasks |

Carried over verbatim (tested code, not rewrites): `client.py` (empty-content guard),
`tools.py` (path-scoped tool layer), `worktree.py`, `resource.py` (admission control),
`learning.py`, `grounding.py`, `transcript.py`, `preflight.py`. `config.py` and `db.py` were
extended (budgets/tiers; repos/events/approvals/usage tables). `models.py` was replaced by
`schemas.py` (adds the director action vocabulary).

## 2. The director action loop

Each iteration the director returns exactly one JSON object:

```
{"action": "delegate",   "role": "implementer|test_writer|reviewer|fixer", "instruction": "...", "context": "..."}
{"action": "fan_out",    "delegations": [ ...up to 8... ]}
{"action": "run_tests",  "command": "..."}          # harness runs it; result is ground truth
{"action": "read_file",  "path": "..."}
{"action": "list_dir",   "path": "..."}
{"action": "done",       "summary": "...", "files_changed": [...], "risks": [...]}
{"action": "escalate",   "reason": "..."}
```

The harness (`DirectorLoop` + `Orchestrator`) enforces: schema validation with one stricter
retry then honest block; loop/wall-clock/token budgets; resource admission before every model
dispatch; grounding lint on `done` claims; per-task git worktree isolation.

Workers are stateless fresh-context calls — the AutoDnD pattern that produced the only grounded
outputs in prior experiments. Model-to-model communication routes only through structured
artifacts (delegation specs, worker results, verdicts), never free-form conversation.

## 3. Autonomy tiers and the inbox

Trust is earned per repo, gradually. Tier semantics in README §"Autonomy tiers". The inbox UI
(Inbox / Task / Fleet views) is the human's adjudication surface: approvals are first-class DB
rows with lazy expiry (no threads, no blocking prompts). The default tier is `suggest` — the
crew drafts, the human approves. Nothing is pushed, ever; `act_and_merge` merges locally only.

## 4. Always-on operation

The service is always-on (launchd plist in `launchd/`, `KeepAlive=true`); the director is
invoked per trigger, not resident. Persistent identity lives in state (SQLite + JSONL
transcripts + lessons), rebuilt into fresh context per invocation. Triggers: git hooks
(`install-hooks` writes post-commit/post-merge that drop event files), file-watch (any process
can drop events), scheduled sweeps (`sweep --emit`; run via launchd/cron nightly). The morning
digest (`digest.py`) summarizes overnight activity for coffee-time adjudication.

## 5. Budget governor

`usage` table accumulates tokens + wall-clock per UTC day; `Orchestrator.check_budget()` blocks
intake when the daily budget is exhausted. Per-task: `max_loops_per_task`,
`max_task_wall_clock_seconds`, `max_task_token_budget` (director-loop tokens per task — its
own knob, no longer conflated with the daily budget). Exhaustion blocks honestly with numbers
attached — never silently.

## 6. Learning layer

Carried from CodeHost unchanged in spirit: outcome scoring, task-type classification,
append-only lessons injected into director prompts, pending model_fallback/escalate
recommendations that are never applied silently. The one honest gap remains: lessons are
deterministic templates, not director-distilled summaries. Director-distilled lessons are a
Phase 3 item — written only after the live loop has produced real failure patterns to distill.

## 7. Phases

- **Phase 0–1 (done, offline):** scaffold, carried primitives, schemas, director loop,
  orchestrator, triggers, digest, bakeoff, webapp, CLI. 54 unit tests passing. Resource
  admission control live-verified against real memory pressure (blocked dispatch under swap
  pressure, 2026-12-08).
- **Phase 2 (next): live end-to-end.** Per the lessons of all four prior projects, the live
  run against LM Studio is *this phase's* exit criterion, not a deferred milestone: a real
  small task on a real repo completes plan → implement → tests → review with the director
  choosing its own actions. Known risk from CodeHost: glm-4.7-flash returns empty content
  after burning reasoning budget on multi-iteration loops — mitigations already in config
  (high max_tokens, direct-answer prompts); `bakeoff` measures it empirically.
- **Phase 3:** always-on (launchd), triggers wired to a real watched repo, morning digest
  via cron, first autonomy-tier promotion decisions.
- **Phase 4:** director-distilled lessons; review-quote grounding (reviewer quotes verified
  against the actual diff); bakeoff cadence after every model swap.

## 8. Decisions recorded

1. **Inbox-first UI, not chat** — the human's role is triage/adjudication; chat implies
   synchronous turn-taking, which contradicts always-on.
2. **Service always-on, director invoked** — context is ephemeral; state is durable.
3. **Per-repo autonomy tiers, default `suggest`** — trust earned gradually beats "fully
   unattended from day one" (CodeHost's risk section quietly assumed it would work).
4. **Fan-out parallelism is same-model-first** — one loaded instance serves concurrent
   requests; different-model parallelism costs memory and goes through admission control.
5. **Live verification is a phase exit criterion** — the failure mode of all four prior
   projects was deferred live runs.