# Pivot Plan: CodeCrewAgent → "LCC" (Group-Chat Orchestrated Multi-Model Workspace)

Date: 2026-12-14 · Repo: https://github.com/lzhang7/LCC.git · Status: proposed

## 0. The vision in one paragraph

A single, always-visible **group chat transcript** where the human and many local models
coexist as named participants. The human orchestrates manually via **@mentions**
(`@Inkling-2-mini, review the markdown that Qwen just produced`), can **reply-in-thread**
to fork parallel conversations, configures **which models are loaded** (with context size
and memory budget) the way LM Studio does, and lets models **@mention each other** during
generation when they want a second opinion. The harness stays the safety layer: budgets,
schema validation, admission control, and honest failures all survive the pivot — what
changes is the *shape of the interaction*, from director-delegates-to-workers to
chat-native orchestration where the human is the director but models can self-organize.

## 1. What we keep vs. what we replace

The pivot is a UI-and-protocol pivot, not a rewrite. Much of the codebase is transport-agnostic
and survives intact:

| Component | Disposition |
|---|---|
| `client.py` (LM Studio OpenAI-compat client, empty-content guard) | **Keep as-is**, extend with LM Studio runtime API (load/eject/models) |
| `resource.py` (memory admission control, zero-swap guardrail) | **Keep** — becomes the gate for both chat dispatches and model loads |
| `db.py` (SQLite, migrations) | **Extend** — new `messages`, `threads`, `mentions`, `model_registry` tables |
| `transcript.py` | **Adapt** — transcript events become chat messages (single source of truth) |
| `schemas.py` (strict JSON + extraction) | **Extend** — add a `MessageEnvelope` schema for model-authored mentions |
| `tools.py`, `worktree.py`, `grounding.py` | **Keep** — file-touching actions still route through the path-scoped tool layer |
| `orchestrator.py` (queue, budgets, resource gate) | **Adapt** — task queue becomes per-thread dispatch queue; budgets become per-thread + global |
| `director.py` (JSON action loop) | **Repurpose** — the director becomes a *chat router/summarizer*, not the control-flow owner; the human owns control flow now |
| `webapp.py` + `web/static/` (inbox UI) | **Replace** — new group-chat UI; inbox becomes a sidebar/thread-list view |
| `triggers.py`, `digest.py`, `bakeoff.py`, `learning.py` | **Keep dormant** — still useful; bakeoff feeds the model registry; digest becomes a per-thread morning digest later |

The key architectural sentence for the pivot: **the chat log is the database.** Every message —
human or model — is a durable, addressable row. Nothing is ephemeral that the user might
want to reply to.

## 2. Core concepts

### 2.1 Participants and the model registry

- A **participant** is a stable named identity (`User`, `Qwen`, `Inkling`, `GLM`, …) backed by
  either a human or an LM Studio model key. Names are user-aliasable; the registry maps
  participant → `{model_key, context_length, max_tokens, role_tags}`.
- New table `model_registry`: loaded/idle/ejected state, assigned context budget, per-participant
  color/avatar in the UI. `config/models.yaml` role assignments seed it; the UI edits it.

### 2.2 The global transcript

- One ordered message stream per **channel**; a channel is just a thread with `parent = NULL`.
- Message row: `{id, channel_id, parent_id (reply-to), author (participant), body, kind,
  created_at, token_count, meta_json}`. `kind ∈ {user, model, system, mention_request,
  mention_response, error, budget_block}` — errors and budget blocks are *visible chat
  messages*, never silent drops (the AutoDnD honesty pattern, now user-visible).
- Streaming: model output streams into a placeholder message via SSE, then finalizes.
  The UI renders in-flight tokens exactly like LM Studio's chat does.

### 2.3 @mention routing (human-driven)

Parsing rule (deterministic, tested offline):

1. Scan the user message for `@<ParticipantName>` tokens (case-insensitive, prefix-match on
   unique alias; ambiguous matches produce a UI disambiguation chip, not a guess).
2. Each mentioned participant gets its own **dispatch**: prompt = user message (optionally
   with referenced prior messages inlined as quoted context) + that participant's system
   persona. Dispatches run **concurrently** subject to the resource gate.
3. Un-mentioned messages go to the channel's **default responder** (configurable; may be
   "none" for pure note-taking channels).

### 2.4 Agent-to-agent mentions

During generation a model may emit a trailing structured block:

```json
{"mentions": [{"to": "Inkling", "kind": "review_request", "context": "…", "hop": 1}]}
```

- The harness **strips this block from the visible message** and renders it as its own chat
  message (`kind=mention_request`), so agent traffic is *also* part of the transcript —
  the group chat is the inter-agent bus. This deliberately reverses CodeHost's
  "no free-form conversation between models" rule; the mitigation is structure, not silence:
- **Hop budgets**: every mention_request carries `hop`; chains are capped
  (`max_mention_hops`, default 4) and per-message mention fan-out is capped (default 3).
- **Loop-breaking**: a participant may not mention the immediately-preceding mentioner more
  than `N` times consecutively (default 2) — echo storms become a visible `budget_block`
  message, honestly reported with numbers.
- All model-authored mentions still pass schema validation + the same admission control
  as human-triggered dispatches. No model gets a privileged path.

### 2.5 Reply & threads (forking)

- **Reply** on any message → new message with `parent_id`, rendered indented (one level of
  visual nesting max; deeper structure is by *channel*, not by CSS).
- **"In this thread"** → spawns a **child channel** seeded with the parent message (and
  optionally the last N messages of context). Child channels appear in the sidebar, can run
  concurrently with the parent, and can be "merged back" by posting a summary message into
  the parent channel (manual merge — the human decides what propagates).
- Threads give natural isolation for concurrent experiments: e.g. two Inkling variants asked
  the same question, each in its own thread, both streaming live.

### 2.6 Model loading & memory (the LM Studio-style surface)

- Sidebar panel **Models**: list of available models (from LM Studio `/api/v0/models`),
  each with: load/eject toggle, context-length slider, resident-memory estimate, and a global
  **memory budget bar** (used ceiling GB / hard ceiling GB, swap indicator) reusing
  `resource.py`'s numbers.
- Loading uses LM Studio's runtime API (`POST /api/v0/models/load`,
  `POST /api/v0/models/eject`) rather than lazy load-on-first-token — explicit loading is the
  feature. The app never silently ejects a model the user pinned.
- **Admission control stays in front of everything**: a mention dispatch to an unloaded model
  triggers a load *only if* the resource gate admits it; otherwise the UI shows a blocked
  state with the memory numbers attached (same UX as the current orchestrator block).

## 3. Target UI layout

```
┌────────────────────────────────────────────────────────────┐
│ LCC        [channel/ thread list ▾]        [Models panel] │
├──────────────┬─────────────────────────────────────────────┤
│ Channels     │  Qwen          14:02                      │
│  # general   │  ┌───────────────────────────────────────┐ │
│  # review…   │  │ @Inkling-2-mini please review this…   │ │
│  Threads:     │  └───────────────────────────────────────┘ │
│   ↳ fork-1    │  Inkling        14:03  ▸ streaming…        │
│              │  [reply] [fork thread] [re-run]             │
├──────────────┴─────────────────────────────────────────────┤
│ [@ autocomplete] composer                        [send ▾] │
└────────────────────────────────────────────────────────────┘
```

- Composer: `@` opens autocomplete over participant aliases; `Tab`/`Enter` completes.
- Message actions: **Reply**, **Fork thread**, **Copy**, **Re-run**, **Cite as context**.
- Per-message metadata footer: model, tokens, latency, hop count (agent messages).
- No build step, same FastAPI + vanilla JS pattern that has worked in every prior project.

## 4. Data model (delta)

```sql
-- channels: thread roots and top-level channels
CREATE TABLE channels (id TEXT PRIMARY KEY, name TEXT, parent_channel_id TEXT,
                       created_at REAL, pinned_model TEXT, config_json TEXT);
-- messages: the transcript IS the database
CREATE TABLE messages (id TEXT PRIMARY KEY, channel_id TEXT NOT NULL,
                       parent_message_id TEXT, author TEXT NOT NULL,
                       kind TEXT NOT NULL, body TEXT NOT NULL,
                       token_count INT, hop INT DEFAULT 0,
                       created_at REAL, meta_json TEXT);
-- participants & registry
CREATE TABLE participants (name TEXT PRIMARY KEY, kind TEXT,          -- human|model
                          model_key TEXT, color TEXT, persona TEXT);
CREATE TABLE model_state (model_key TEXT PRIMARY KEY,
                         load_state TEXT,                            -- loaded|ejected|idle
                         context_budget INT, pinned INT);
-- budgets stay global+per-channel (reuse existing budgets table, add channel_id)
```

Indexes: `(channel_id, created_at)` for transcript reads; `(author)` for per-model stats
(which feeds bakeoff/learning later).

## 5. API surface (delta)

- `GET/POST /api/channels`, `POST /api/channels/{id}/fork`
- `GET /api/channels/{id}/messages?after=<ts>` (poll) + `GET /api/stream` (SSE, all channels, filtered client-side)
- `POST /api/messages` `{channel_id, body, parent_id?}` → parses mentions, fans out dispatches, streams replies
- `GET /api/models` (available + resident + memory bar), `POST /api/models/load`, `POST /api/models/eject`
- `POST /api/participants` (alias/persona editing)
- Existing `/api/inbox` endpoints kept read-only during transition (tasks view becomes a "Jobs" tab)

## 6. Phases (live runs are exit criteria — the standing rule)

**Phase G0 — Git + skeleton (this commit).**
Repo pushed to LCC master; pivot plan merged; new DB tables land with migration + offline
tests for mention parsing, hop budgets, loop-breaking, channel forking. *Exit: tests green
offline; `git push` verified.*

**Phase G1 — Chat core (single model, no mentions).**
Group chat UI + transcript-as-DB + SSE streaming + model registry sidebar with load/eject
via LM Studio runtime API + memory bar. Default-responder routing only. *Exit: live run —
two-way chat with one model, reload survives restart, memory bar reflects real load state.*

**Phase G2 — @mentions + concurrency.**
Mention parsing, autocomplete, concurrent dispatch per mention, admission control in front
of loads/dispatches, per-message metadata footers. *Exit: live run — `@Inkling-2-mini,
review the markdown that Qwen just produced` produces both model replies in one round;
a mention to an unloaded model under swap pressure is honestly blocked with numbers.*

**Phase G3 — Threads.**
Reply + fork-to-child-channel, sidebar thread list, merge-back-by-summary, concurrent
streaming across threads. *Exit: live run — fork two parallel threads from one message;
both complete; parent channel unaffected.*

**Phase G4 — Agent-to-agent mentions.**
Structured mention blocks stripped from visible output, rendered as chat messages, hop
budgets + echo-loop breaking, per-channel mention policy (allow/deny/quiet-hours).
*Exit: live run — a review_request chain Qwen→Inkling→(block at hop cap) visible end-to-end
in the transcript, with the budget block shown as a chat message.*

**Phase G5 — Re-attach the crew.**
Triggers post into channels (git hooks → `#general`), bakeoff results populate the model
registry, digest becomes per-thread morning summary. Director repurposed as optional
channel summarizer. *Exit: a watched repo commit produces a channel message; bakeoff swap
proposal appears as a chat message the human approves with a reply.*

## 7. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Mention echo storms between models | hop caps, consecutive-mention breaker, visible budget_block (G4) |
| Memory thrash from concurrent mention dispatches loading multiple models | admission control gates *every* dispatch; pinned models can't be auto-ejected |
| Prompt injection across agents (one model's output becomes another's prompt) | agent-authored context is size-capped and schema-wrapped; humans can mute a participant; nothing auto-executes tool actions from chat text in G1–G4 |
| Context bloat in long channels | per-channel context window policy: composer sends last N messages + replies-to chain only; "Cite as context" makes selection explicit |
| Regression of tested guarantees (grounding, budgets) | all guarantees move *with* the code they live in; every phase adds offline tests before live runs |

## 8. Naming

Repo is `LCC` (working title: **L**ocal **C**rew **C**hat / or "LM Studio Chat Crew").
Package name `codecrew` stays for now to preserve import paths and test history; a rename is
a trivial follow-up once the pivot's shape is proven in G1–G2.