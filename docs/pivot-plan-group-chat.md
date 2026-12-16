# Pivot Plan: LCC — Leons Code Crew (Group-Chat Orchestrated Multi-Model Workspace)

Date: 2026-12-14 · Repo: https://github.com/lzhang7/LCC.git · Package: `lcc` · Status: G0–G3 live-verified (2026-12-15); G4+ proposed

> **Rename (2026-12-14):** the project is now **LCC — Leons Code Crew**, matching the git
> remote. Directory, package (`src/lcc`), pyproject, launchd plist, and all docs use the
> new name. Historical git history is preserved.

## 0. The vision in one paragraph

A single, always-visible **global chat transcript** — the primary method of interaction —
where the human and many local models coexist as named participants. The human orchestrates
manually via **@mentions** (`@Inkling-2-mini, review the markdown that Qwen just produced`),
configures **which models are loaded** (with context size and memory budget) the way LM
Studio does, and can **reply-in-thread** to fork parallel conversations. Other chats exist
too — 1:1 human↔model, 1:1 model↔model, and group chats with different sets of models —
but the global "everyone is in here" chat is the default workspace. The human can also
designate a **Triage** model: a message with no @ tag is routed to Triage, which answers
it directly or hands it off to another model (fulfill or pass-on decision). Models can
**@mention each other** inline in the chat when they want a second opinion; agent traffic
is visible in the transcript for auditability. The harness stays the safety layer:
budgets, schema validation, admission control, and honest failures all survive the pivot —
what changes is the *shape of the interaction*, from director-delegates-to-workers to
chat-native orchestration where the human is the director but models can self-organize.

## 1. What we keep vs. what we replace

The pivot is a UI-and-protocol pivot, not a rewrite. Much of the codebase is transport-agnostic
and survives intact:

| Component | Disposition |
|---|---|
| `client.py` (LM Studio OpenAI-compat client, empty-content guard) | **Keep** the empty-content guard and error discipline; **extend** with the LM Studio **v1 REST API** (`GET /api/v1/models`, `POST /api/v1/models/load`, `POST /api/v1/models/unload`, `POST /api/v1/chat`) |
| `resource.py` (memory admission control, zero-swap guardrail) | **Keep** — becomes the gate for both chat dispatches and model loads |
| `db.py` (SQLite, migrations) | **Extend** — new `channels`, `messages`, `participants`, `model_state` tables |
| `transcript.py` | **Adapt** — transcript events become chat messages (single source of truth) |
| `schemas.py` (strict JSON + extraction) | **Extend** — add a `Mention`/`TriageDecision` schema for model-authored structured blocks |
| `tools.py`, `worktree.py`, `grounding.py` | **Keep** — file-touching actions still route through the path-scoped tool layer |
| `orchestrator.py` (queue, budgets, resource gate) | **Adapt** — task queue becomes per-channel dispatch queue; budgets become per-channel + global |
| `director.py` (JSON action loop) | **Repurpose** — the director becomes a *chat router/summarizer*, not the control-flow owner; the human owns control flow now |
| `webapp.py` + `web/static/` (inbox UI) | **Replace** — new group-chat UI; inbox becomes a sidebar/thread-list view |
| `triggers.py`, `digest.py`, `bakeoff.py`, `learning.py` | **Keep dormant** — still useful; bakeoff feeds the model registry; digest becomes a per-channel morning digest later |

The key architectural sentence for the pivot: **the chat log is the database.** Every
message — human or model — is a durable, addressable row. Nothing is ephemeral that the
user might want to reply to or audit.

## 2. Core concepts

### 2.1 Participants and the model registry

- A **participant** is a stable named identity (`User`, `Qwen`, `Inkling`, `GLM`, …) backed
  by either a human or an LM Studio model key. Names are user-aliasable; the registry maps
  participant → `{model_key, context_length, max_tokens, role_tags}`.
- One participant is designated **Triage** (`role=triage`). Triage is not special-cased in
  the transport layer — it is a participant with a special persona and a structured
  decision-block schema, so the same dispatch path handles it.
- New table `model_state`: loaded/idle/ejected state, assigned context budget, per-participant
  color/avatar in the UI. `config/models.yaml` role assignments seed it; the UI edits it.

### 2.2 Channels (the taxonomy)

Channels are the containers of messages. The global channel is a channel with
`kind=global`; everything else is created by the user:

| Kind | Created by | Members | Purpose |
|---|---|---|---|
| `global` | always exists (`# general`) | everyone (all models) | primary method of interaction |
| `dm` | user | `User` + one model | 1:1 human↔model |
| `dm` | user | one model + one model | 1:1 model↔model (auditable) |
| `group` | user | any set of participants | other group chats |
| `thread` | user (fork) | parent channel's members | fork from a message (see §2.5) |

- A channel is a durable, addressable DB row: `{id, name, kind, parent_channel_id, members,
  default_responder, mention_policy, created_at}`.
- **`default_responder`** is either `triage`, a named model, or `none` — it decides what
  happens to a message that has no @ mentions (see §2.4).
- **`mention_policy`** per channel: allow / deny / quiet-hours — agent-authored mentions are
  gated by the channel they arrive in, not by global policy.

### 2.3 The transcript (one ordered stream per channel)

- Message row: `{id, channel_id, parent_message_id (reply-to), author (participant), body,
  kind, created_at, token_count, hop, meta_json}`.
  `kind ∈ {user, model, system, mention_request, mention_response, triage_decision,
  error, budget_block}` — errors and budget blocks are *visible chat messages*, never
  silent drops (the AutoDnD honesty pattern, now user-visible).
- Streaming: model output streams into a placeholder message via SSE, then finalizes.
  The UI renders in-flight tokens exactly like LM Studio's chat does.

### 2.4 @mention routing (human-driven)

Parsing rule (deterministic, tested offline):

1. Scan the message for `@<ParticipantName>` tokens (case-insensitive, prefix-match on
   unique alias; ambiguous matches produce a UI disambiguation chip, not a guess).
2. Each mentioned participant gets its own **dispatch**: prompt = user message (optionally
   with referenced prior messages inlined as quoted context) + that participant's system
   persona. Dispatches run **concurrently** subject to the resource gate.
3. **No mentions → Triage.** The message is dispatched to the channel's `default_responder`
   (usually the designated Triage participant). Unmentioned messages never go unhandled —
   they get a visible answer, a visible budget block, or a visible error.

### 2.5 Triage — fulfill-or-handoff

When a message arrives with no @ mentions, the harness sends it to the Triage participant
with a decision prompt:

```json
{"mentions": [{"to": "Inkling", "kind": "handoff", "context": "…", "hop": 1}]}
```

Triage emits a structured decision block (same mechanism as agent-to-agent mentions):

```json
{"decision": "fulfill" | "handoff", "to": "Inkling", "reason": "…"}
```

- **`fulfill`** → Triage answers in-channel; the decision block is rendered as a visible
  `triage_decision` message (auditable), then the answer streams normally.
- **`handoff`** → the harness renders `triage_decision` ("Triage → Inkling: <reason>") and
  dispatches to the named target with the original message + Triage's handoff note.
- Hop budgets and loop-breaking apply to handoffs exactly as to agent mentions
  (§2.6). A Triage handoff is hop 1; the target's reply is hop 2; chains cap at
  `max_mention_hops` (default 4).
- If Triage itself is unavailable (not loaded, blocked by the resource gate, or fails to
  emit a valid decision), the harness falls back to a visible `error` message in the
  channel — never a silent drop.

### 2.6 Agent-to-agent mentions (inline, auditable)

- During generation, a model may emit a trailing structured block:

  ```json
  {"mentions": [{"to": "Inkling", "kind": "review_request", "context": "…", "hop": 1}]}
  ```

- The harness **strips this block from the visible message** and renders it as its own
  chat message (`kind=mention_request`), so agent traffic is *also* part of the transcript —
  the group chat is the inter-agent bus. This deliberately reverses CodeHost's
  "no free-form conversation between models" rule; the mitigation is structure, not silence:
- **Hop budgets**: every mention carries `hop`; chains are capped (`max_mention_hops`,
  default 4) and per-message mention fan-out is capped (default 3).
- **Loop-breaking**: a participant may not mention the immediately-preceding mentioner more
  than `N` times consecutively (default 2) — echo storms become a visible `budget_block`
  message, honestly reported with numbers.
- **Channel mention policy**: agent-authored mentions are checked against the channel's
  `mention_policy` before dispatch.
- All model-authored mentions still pass schema validation + the same admission control
  as human-triggered dispatches. No model gets a privileged path.
- **Format decision (2026-12-14):** agent-to-agent exchanges happen **inline in the global
  chat** with @ tags — one durable, auditable stream rather than a spawned 1:1 chat per
  exchange. 1:1 model↔model channels remain available for when the user wants isolation;
  "fork thread" from any message is the explicit escape hatch. This is the recommended
  default; spawning a channel per agent exchange would multiply channels, streams and DB
  writes for no auditability gain.

### 2.7 Reply & threads (forking)

- **Reply** on any message → new message with `parent_id`, rendered indented (one level of
  visual nesting max; deeper structure is by *channel*, not by CSS).
- **"In this thread"** → spawns a **child channel** seeded with the parent message (and
  optionally the last N messages of context). Child channels appear in the sidebar, can run
  concurrently with the parent, and can be "merged back" by posting a summary message into
  the parent channel (manual merge — the human decides what propagates).
- Threads give natural isolation for concurrent experiments: e.g. two Inkling variants asked
  the same question, each in its own thread, both streaming live.

### 2.8 Model loading & memory (the LM Studio-style surface)

- Sidebar panel **Models**: list of available models from the LM Studio **v1 REST API**
  (`GET /api/v1/models`), each with: load/eject toggle, context-length slider,
  resident-memory estimate, and a global **memory budget bar** (used ceiling GB / hard
  ceiling GB, swap indicator) reusing `resource.py`'s numbers.
- Loading uses `POST /api/v1/models/load` (`{model, context_length}`) and ejecting uses
  `POST /api/v1/models/unload` (`{instance_id}`) rather than lazy load-on-first-token —
  explicit loading is the feature. The app never silently ejects a model the user pinned.
- **Admission control stays in front of everything**: a mention dispatch to an unloaded
  model triggers a load *only if* the resource gate admits it; otherwise the UI shows a
  blocked state with the memory numbers attached (same UX as the current orchestrator block).

## 3. Target UI layout

```
┌────────────────────────────────────────────────────────────┐
│ LCC        [channel / thread list ▾]        [Models panel] │
├──────────────┬─────────────────────────────────────────────┤
│ Channels     │  Qwen          14:02                        │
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
- Per-message metadata footer: model, tokens, latency, hop count (agent messages),
  triage decisions.
- No build step, same FastAPI + vanilla JS pattern that has worked in every prior project.

## 4. Data model (delta)

```sql
-- channels: global + user-created chats
CREATE TABLE channels (id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
                       parent_channel_id TEXT, members TEXT NOT NULL DEFAULT '[]',
                       default_responder TEXT NOT NULL DEFAULT 'triage',
                       mention_policy TEXT NOT NULL DEFAULT 'allow',
                       created_at TEXT NOT NULL);
-- messages: the transcript IS the database
CREATE TABLE messages (id TEXT PRIMARY KEY, channel_id TEXT NOT NULL REFERENCES channels(id),
                       parent_message_id TEXT, author TEXT NOT NULL,
                       kind TEXT NOT NULL, body TEXT NOT NULL,
                       token_count INT, hop INT DEFAULT 0,
                       created_at TEXT NOT NULL, meta_json TEXT);
-- participants & registry
CREATE TABLE participants (name TEXT PRIMARY KEY, kind TEXT NOT NULL,   -- human|model
                          model_key TEXT, color TEXT, persona TEXT, role TEXT DEFAULT 'default');
-- model state
CREATE TABLE model_state (model_key TEXT PRIMARY KEY,
                          load_state TEXT DEFAULT 'idle',              -- loaded|idle|ejected
                          context_budget INT, pinned INT DEFAULT 0);
-- budgets stay global+per-channel (reuse existing budgets table, add channel_id)
```

Indexes: `(channel_id, created_at)` for transcript reads; `(author)` for per-model stats
(which feeds bakeoff/learning later); `(channel_id)` on channels.

## 5. API surface (delta)

- `GET/POST /api/channels`, `GET/POST /api/channels/{id}`, `DELETE /api/channels/{id}`
- `POST /api/channels/{id}/fork` (thread fork)
- `GET /api/channels/{id}/messages?after=<ts>` (poll) + `GET /api/stream` (SSE, all channels, filtered client-side)
- `POST /api/messages` `{channel_id, body, parent_id?}` → parses mentions, fans out dispatches, streams replies
- `GET /api/models` (available + resident + memory bar), `POST /api/models/load`, `POST /api/models/unload`
- `POST /api/participants` (alias/persona editing), `GET /api/participants`
- Existing `/api/inbox` endpoints kept read-only during transition (tasks view becomes a "Jobs" tab)

## 6. Phases (live runs are exit criteria — the standing rule)

**Phase G0 — Rename + skeleton (this commit).**
Repo already pushed to LCC master; pivot plan merged; project renamed (`lcc` package,
`LCC` directory); new DB tables land with migration + offline tests for mention parsing,
hop budgets, loop-breaking, channel forking, and triage decision-block parsing.
*Exit: tests green offline; `git push` verified.*

**Phase G1 — Global chat core (single model, no mentions).**
Global chat UI + transcript-as-DB + SSE streaming + model registry sidebar with load/eject
via the LM Studio **v1** API + memory bar. Default responder = the single loaded model.
*Exit: live run — two-way chat with one model, reload survives restart, memory bar reflects
real load state.*

**Phase G2 — @mentions + Triage + concurrency.**
Mention parsing, autocomplete, concurrent dispatch per mention, Triage fulfill-or-handoff
decision prompt, per-message metadata footers. *Exit: live run — `@Inkling-2-mini, review
the markdown that Qwen just produced` produces both model replies in one round; a bare
message is answered by Triage with a visible decision (fulfill or handoff); a mention to
an unloaded model under swap pressure is honestly blocked with numbers.*

**Phase G3 — Channels (1:1 and group) (2026-12-15) — live-verified.**
Channel creation UI (dm/group/thread), member management, per-channel `default_responder`,
per-channel `mention_policy` (stored + editable; agent-mention enforcement lands in G4),
merge-back-by-summary. *Exit: live run — create a 1:1 user↔model chat and a model↔model
chat; both complete; parent channel unaffected.* ✅ all met 2026-12-15 (207 offline tests;
live: both channel kinds completed with real model replies, member scoping blocked a
non-member mention, threading + fork/merge-back round-tripped, global channel unaffected).

**Phase G4 — Agent-to-agent mentions.**
Structured mention blocks stripped from visible output, rendered as chat messages, hop
budgets + echo-loop breaking, per-channel mention policy. *Exit: live run — a review_request
chain Qwen→Inkling→(block at hop cap) visible end-to-end in the transcript, with the
budget block shown as a chat message.*

**Phase G5 — Re-attach the crew.**
Triggers post into channels (git hooks → `# general`), bakeoff results populate the model
registry, digest becomes per-channel morning summary. Director repurposed as optional
channel summarizer. *Exit: a watched repo commit produces a channel message; bakeoff swap
proposal appears as a chat message the human approves with a reply.*

## 7. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Mention echo storms between models | hop caps, consecutive-mention breaker, visible budget_block (G4) |
| Memory thrash from concurrent mention dispatches loading multiple models | admission control gates *every* dispatch; pinned models can't be auto-ejected |
| Prompt injection across agents (one model's output becomes another's prompt) | agent-authored context is size-capped and schema-wrapped; humans can mute a participant; nothing auto-executes tool actions from chat text in G1–G4 |
| Triage misroute (handing a message to the wrong model) | decision block is rendered as a visible `triage_decision` message; user can reply to it and correct the routing; Triage gets the full participant list in its prompt |
| Context bloat in long channels | per-channel context window policy: composer sends last N messages + replies-to chain only; "Cite as context" makes selection explicit |
| Regression of tested guarantees (grounding, budgets) | all guarantees move *with* the code they live in; every phase adds offline tests before live runs |

## 8. Naming

Repo is `LCC` — **L**eons **C**ode **C**rew — matching the git remote (https://github.com/lzhang7/LCC.git).
Package is `lcc` (directory `LCC/`). Historical git history is preserved; the rename is
a tree rename only.
