# LCC — Leons Code Crew

> **Pivot in progress (2026-12-14):** moving toward a group-chat orchestrated multi-model
> workspace — see [docs/pivot-plan-group-chat.md](docs/pivot-plan-group-chat.md).
> **Renamed 2026-12-14** to **LCC — Leons Code Crew**, matching the git remote.

An independent coding agent crew: a large reasoning **director** model that plans and *dynamically
delegates* to smaller worker models over local LM Studio — with an inbox-first UI, autonomy tiers,
triggers, a morning digest, and a learning layer. Built on the lessons of four prior attempts
(CodeHost, AutoWriter/dual-model-writing-workspace, CoAuthor, AutoDnD); see
[docs/development-plan.md](docs/development-plan.md) for what was carried over and what changed.

**The core difference from CodeHost:** CodeHost froze control flow into a fixed DAG
(intake → plan → implement → test → review → fix). Here the director *decides* control flow:
each loop iteration it emits exactly one JSON action (`delegate`, `fan_out`, `run_tests`,
`read_file`, `list_dir`, `done`, `escalate`), the harness validates it against strict schemas,
executes it, and feeds the result back. The director proposes; the harness disposes.

## Quickstart

```bash
# offline tests (no LM Studio needed) — 207 tests
PYTHONPATH=src python3 -m unittest discover -s tests -v

# run one task against the director loop (needs LM Studio at 127.0.0.1:1234)
PYTHONPATH=src python3 -m lcc.cli run "add a docstring to hello.py" --repo /path/to/repo

# inbox UI on 127.0.0.1:8765
PYTHONPATH=src python3 -m lcc.cli serve --port 8765

# measure model reliability before trusting a swap (the AutoDnD lesson, automated)
PYTHONPATH=src python3 -m lcc.cli bakeoff --models "zai-org/glm-4.7-flash,qwen/qwen4-35b-a3b" --prompts prompts.tsv

# morning digest (run via launchd/cron)
PYTHONPATH=src python3 -m lcc.cli digest

# trigger events: git hooks, file-watch, scheduled sweeps
PYTHONPATH=src python3 -m lcc.cli install-hooks --repo /path/to/repo
PYTHONPATH=src python3 -m lcc.cli sweep --repo /path/to/repo --emit
PYTHONPATH=src python3 -m lcc.cli ingest --auto-run
```

## The human-facing UI: an inbox first — and now a chat

The control surface is a local single-page app (FastAPI + vanilla JS, no build step) organized
around four views:

1. **Inbox/Triage** — the home screen. Task queue, pending approvals, trigger events, and
   learning recommendations in one place. The human's job is triage and adjudication,
   not conversation. Target: clear it in two minutes a day.
2. **Task view** — timeline of transcript events per task (SSE-streamed live), stages, verdicts.
3. **Fleet view** — memory headroom gauge, per-role success rates, lessons, repo autonomy tiers.
4. **Chat** (G1/G2) — the group-chat transcript: `# general` global channel, `@`-mention fan-out
   to named model participants, Triage routing for unmentioned messages, live SSE tail, and the
   models/memory sidebar. The pivot makes this the primary interaction surface over time.

Approval gates are first-class DB objects (`approvals` table), never an off-by-default toggle:
every gate type has an autonomy tier you tune **per repo**, and trust is earned gradually.

## Autonomy tiers (per repo)

| Tier | What the crew may do unprompted |
|---|---|
| `observe` | watch and log events only; never create tasks |
| `suggest` *(default)* | draft candidate tasks into the inbox for human approval |
| `act_on_branch` | run tasks autonomously in a per-task git worktree; human reviews/merges |
| `act_and_merge` | additionally merge a passing branch locally (never push) |

Set with `lcc tiers --repo <path> --tier <tier>` or the Fleet view.

## Always-on autonomy without a resident model

The **service** is always-on (launchd, `KeepAlive`); the director is **invoked, not resident**.
Its persistent identity lives in state — task ledger, lessons, repo tiers, usage budget — and
each invocation rebuilds fresh context from that state (the AutoDnD pattern that demonstrably
worked). Context is ephemeral; state is durable.

Three trigger classes feed the queue: human intake, event triggers (git hooks, file-watch), and
scheduled sweeps. The **morning digest** (`data/digests/digest-<date>.md`) is the autonomy
feature that makes unattended operation safe: the crew works overnight in worktrees; you
adjudicate over coffee.

## Guarantees (enforced by the harness, never trusted from a model)

- Every model output is schema-validated; unparseable output becomes an explicit `parse_error`
  transcript entry — never a fabricated success (AutoDnD pattern).
- Tests run by the harness itself — a green test result is ground truth, not an agent's claim.
- Grounding lint: every claimed file must exist in the worktree; missing claims block the task.
- Hard budgets: per-task loops/wall-clock/tokens and a daily token+wall-clock governor across
  all tasks. Exhaustion blocks honestly with the numbers attached.
- Resource admission control before every dispatch: hard memory ceiling + zero-swap guardrail.
  Live-verified 2026-12-08: correctly blocked a worker dispatch under 2.2 GB swap pressure.
- Worktree isolation per task; nothing touches the main branch; nothing is ever pushed.
- The learning layer is always on within configured bounds; model-assignment changes are
  *proposed* as pending recommendations, never applied silently.

## Layout

```
LCC/
├── src/lcc/          # the package
│   ├── director.py        # the action loop (the core difference from CodeHost)
│   ├── orchestrator.py    # queue, budgets, resource gate, worktree lifecycle, tiers
│   ├── schemas.py         # strict action/verdict/result schemas + JSON extraction
│   ├── triggers.py        # git hooks, event-file ingestion, repo sweeps
│   ├── digest.py          # morning digest
│   ├── bakeoff.py         # model reliability harness
│   ├── webapp.py          # FastAPI inbox UI + chat API + SSE
│   ├── chat.py            # G1/G2 chat core: transcript-as-DB, @mention routing, Triage
│   ├── mentions.py        # mention parsing, decision blocks, hop budgets, loop-breaking
│   ├── cli.py             # headless entry point
│   └── config.py db.py client.py learning.py resource.py tools.py worktree.py
│       grounding.py transcript.py agents.py preflight.py   # carried from CodeHost
├── web/static/            # inbox UI (no build step)
├── config/models.yaml     # role → model, resource policy, budgets, default tier
├── launchd/               # always-on service template
├── scripts/               # operational helpers (e.g. shrink-director-context.sh)
├── prompts/               # bakeoff prompt corpus
├── docs/development-plan.md
└── docs/pivot-plan-group-chat.md  # the group-chat pivot plan (LCC)
```

## Status

**Phase G3 — Channels (2026-12-15) — live-verified:**
- Channel-aware routing: each channel's `default_responder` decides what an unmentioned
  message does — `triage` (G2 behavior), `none` (recorded, nothing dispatches), or a named
  participant/model key (direct gated dispatch, `via=channel_responder`).
- Member scoping: channels with non-empty `members` scope mention fan-out and Triage
  handoffs — a dispatch target outside the member set is a visible error, never dispatched
  (empty members = unrestricted, the global channel's semantics).
- Reply threading is real: `parent_id` persists as `parent_message_id` (same channel only,
  loud 400 otherwise); the UI indents reply chains (capped at 4 visual levels — deeper
  structure is by channel, per the pivot plan).
- Thread lifecycle: `POST /api/channels/{id}/fork` (child thread seeded with a message),
  `POST /api/channels/{id}/merge` (human-authored merge-back summary lands in the parent
  channel, marker in the child), `PATCH /api/channels/{id}` (members / default_responder /
  mention_policy — validated at write time), `DELETE /api/channels/{id}` (global protected;
  a parent with thread children is refused, not silently cascaded).
- UI: channel create/delete in the sidebar, per-message reply + fork-thread actions,
  merge-back button on thread channels, reply bar above the composer.
- 207 offline tests (21 new G3 tests in tests/test_channels_g3.py); live-verified: a 1:1
  user↔model DM and a model↔model channel both completed with real Qwen replies, member
  scoping blocked a non-member mention without loading anything, reply threading round-tripped,
  fork→merge-back propagated a summary to the parent, and the global channel kept routing
  Triage unaffected throughout.

**Phase G2 — @mentions + Triage (2026-12-15) — live-verified:**
- Mention routing (`chat.dispatch_message`): `@Participant` tokens fan out one dispatch per
  mentioned model participant, run concurrently, each gated by the resource admission check;
  ambiguous or over-cap mentions produce a visible error — routing is never guessed.
- Triage fulfill-or-handoff: unmentioned messages route to the `roles.triage` participant
  (config-driven, seeded idempotently); its decision block is persisted as a visible
  `triage_decision` message, handoffs dispatch the target at hop 1, invalid/missing blocks
  fail loudly with the raw output kept for audit.
- Resource gate in front of every dispatch: a mention to an unloaded model loads it only if
  admission allows; otherwise a visible `budget_block` message carries the real numbers.
- UI: `@`-autocomplete in the composer (Tab/Enter/arrows), per-message metadata footers
  (tokens, latency, model, routing path), triage/budget styling; `GET/POST /api/participants`.
- 186 offline tests (25 new routing tests in tests/test_chat_routing.py); live-verified: `@Qwen` mention
  produced a real Qwen reply; a bare message got a visible Triage `fulfill` decision and an
  answer; `@Flint` under real memory pressure was honestly blocked with the numbers attached.

**Phase G1 — Global chat core (2026-12-15) — live-verified:**
- Transcript-as-DB chat core (`src/lcc/chat.py`): user message persisted before dispatch,
  model reply persisted as a model message, failures persisted as honest error messages.
- Web API: `GET/POST /api/channels`, `GET/POST /api/channels/{id}/messages`, `GET /api/models`
  (LM Studio v1 catalog + resident state + memory bar), `POST /api/models/load|unload`,
  `GET /api/stream` (SSE tail of all channels).
- Chat view in the UI (tab `Chat`): channel list, live transcript, composer, models sidebar.
- 161 offline tests (incl. property/fuzz tests for the mention parser and endpoint-level
  API tests); live two-way chat with Qwen4 through the real client verified, and a
  server restart confirmed the transcript survives.

**Phase 0–2 (partial) — live-verified 2026-12-08:**
- 123 unit tests passing offline (65 original + 58 group-chat pivot tests).
- Resource admission control live-verified: correctly blocked a worker-model dispatch under
  real swap pressure (2.2 GB used) with the numbers attached, per the zero-swap guardrail.
- Live director smoke test passed (`lcc smoke`): a real Qwen4 call through the real
  client produced a schema-validated action — and the director chose `escalate` with an
  honest reason rather than fabricating a `done` claim without repo context.

Next per the pivot plan: **Phase G4 — agent-to-agent mentions** (structured mention blocks
stripped from visible output and rendered as chat messages, hop budgets + echo-loop breaking,
per-channel `mention_policy` enforcement — the column is stored since G3, enforced in G4),
then G5 (re-attach the crew) and the full end-to-end task run
(needs worker-model headroom — see `scripts/shrink-director-context.sh`).
Per the lessons of all four prior projects, **live runs are phase exit criteria, not deferred
milestones**.