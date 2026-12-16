"""Global chat core (group-chat pivot G1/G2/G3) — the transcript IS the database.

G1: a human message is persisted to the channel transcript, the default responder
model is called through the LM Studio client, and the reply is persisted as a
model message. G2 adds routing (`dispatch_message`): @-mentions fan out one
dispatch per mentioned participant, concurrently and behind the resource gate;
unmentioned messages go to the Triage participant (fulfill-or-handoff), or to
the G1 single-responder path when no Triage is designated. G3 adds channel-aware
routing: the channel's `default_responder` decides what an unmentioned message
does (`triage` = G2 behavior, `none` = record only, or a named model
participant = direct gated dispatch); channels with non-empty `members` scope
mention fan-out and triage handoffs to members (empty members = unrestricted,
same semantics as the global channel); `parent_id` gives reply-to real threading
(persisted as `parent_message_id`, validated to live in the same channel).
Everything is durable and addressable — nothing is ephemeral that the user might
want to reply to or audit, and every failure is a visible transcript message,
never a silent drop.

The client is injectable so the whole flow is testable offline (a fake client
with the same call signature), which is what the unit tests do.

Safety decision (documented, audit pass 2026-12-15): the resource gate is
fail-open — when LM Studio cannot be reached the gate returns None ("cannot
assess"), the dispatch is attempted, and any failure surfaces as a visible error
message. The gate never fabricates a block it cannot honestly justify; it only
denies when `check_admission` says no, and the numbers ride along in the visible
budget_block message.
"""
from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import db as lcc_db
from . import mentions as mentions_mod
from .client import LMStudioClient, ClientError


class ChatError(RuntimeError):
    """Raised when a chat dispatch cannot be honestly completed."""


@dataclass
class ChatResult:
    user_message: dict
    model_message: dict | None = None
    error: str | None = None
    tokens: int = 0
    latency_ms: int = 0


# The system prompt for the single-model responder. Deliberately minimal: the
# transcript provides the context; the model should answer directly and honestly.
DEFAULT_SYSTEM_PROMPT = (
    "You are a helpful assistant in a shared chat. Answer the user's latest message "
    "directly and concisely, using the visible transcript as context. Do not claim to "
    "have performed actions you did not perform."
)


def _participant_for_model(participants: list[dict], model_key: str) -> dict | None:
    for p in participants:
        if (p.get("model_key") or "").lower() == model_key.lower():
            return p
    return None


def ensure_participant(db_path: str | Path, model_key: str, name: str | None = None,
                       color: str | None = None) -> dict:
    """Return the model participant for `model_key`, creating it if missing."""
    participants = lcc_db.list_participants(db_path)
    existing = _participant_for_model(participants, model_key)
    if existing:
        return existing
    if not name:
        # Derive a readable participant name from the model key — leading alphabetic run.
        m = re.match(r"([a-zA-Z]+)", model_key.split("/")[-1])
        name = m.group(1).capitalize() if m else model_key.split("/")[-1]
    participant = lcc_db.add_participant(db_path, name=name, kind="model", model_key=model_key, color=color)
    return participant


def ensure_triage_participant(db_path: str | Path, model_key: str, name: str | None = None) -> dict | None:
    """Designate the Triage participant from `model_key`.

    Idempotent: if ANY participant already holds role='triage', that one is kept —
    the registry allows exactly one triage and reassignment is a human decision.
    Returns the triage participant, or None if one already exists under a different name.
    """
    participants = lcc_db.list_participants(db_path)
    for p in participants:
        if p.get("role") == "triage":
            return None
    participant = ensure_participant(db_path, model_key, name=name)
    updated = lcc_db.update_participant(db_path, participant["name"], role="triage")
    return updated


def format_transcript(messages: Iterable[dict], max_messages: int = 20) -> str:
    """Format a channel transcript as a context block for the responder."""
    lines: list[str] = []
    for m in list(messages)[-max_messages:]:
        if m.get("kind") == "system":
            continue
        author = m.get("author") or "?"
        body = (m.get("body") or "").strip()
        if body:
            lines.append(f"{author}: {body}")
    return "\n".join(lines)


def post_user_message(db_path: str | Path, channel_id: str, text: str, *,
                      client: Any = None, model_key: str,
                      max_tokens: int = 2000, system_prompt: str | None = None,
                      history_limit: int = 20, timeout: float | None = None,
                      pre_persisted_user_msg: dict | None = None) -> ChatResult:
    """Persist a user message, dispatch the default responder, persist the reply.

    The user message is persisted BEFORE the call so a crash mid-dispatch leaves
    the transcript honest (the error is also persisted as an error message).
    `pre_persisted_user_msg` lets an internal caller (dispatch_message) reuse the
    user message it already persisted — never double-persist.
    Returns the ChatResult; raises ChatError if the dispatch itself fails.
    """
    if not isinstance(text, str) or not text.strip():
        raise ChatError(f"message must be a non-empty string, got {text!r}")
    if not isinstance(model_key, str) or not model_key.strip():
        raise ChatError(f"model_key must be a non-empty string, got {model_key!r}")
    db_path = Path(db_path)
    lcc_db.get_channel(db_path, channel_id)  # raises if the channel does not exist
    participant = ensure_participant(db_path, model_key)
    author_name = participant["name"]

    user_msg = (pre_persisted_user_msg if pre_persisted_user_msg is not None
                else lcc_db.add_message(db_path, channel_id, author="User", kind="user", body=text.strip()))

    messages = lcc_db.recent_messages(db_path, channel_id, limit=history_limit)
    context = format_transcript(messages, max_messages=history_limit)
    system = (system_prompt or DEFAULT_SYSTEM_PROMPT).strip()
    user_content = (
        f"Transcript so far:\n{context}\n\nRespond to the latest user message: {text.strip()}"
    )

    if client is None:
        client = LMStudioClient(timeout=timeout) if timeout else LMStudioClient()

    started = time.monotonic()
    error: str | None = None
    content: str | None = None
    tokens = 0
    try:
        content, tokens = client.chat_with_usage(model_key, system, user_content, max_tokens=max_tokens)
    except ClientError as exc:
        error = str(exc)
    except Exception as exc:  # any other failure must surface honestly, never silently
        error = f"{type(exc).__name__}: {exc}"
    latency_ms = int((time.monotonic() - started) * 1000)

    if error is not None:
        err_msg = lcc_db.add_message(
            db_path, channel_id, author="system", kind="error",
            body=f"Responder failed: {error}",
            meta={"error": error, "latency_ms": latency_ms},
        )
        return ChatResult(user_message=user_msg, model_message=err_msg, error=error, latency_ms=latency_ms)

    model_msg = lcc_db.add_message(
        db_path, channel_id, author=author_name, kind="model", body=content or "",
        token_count=tokens, hop=0,
        meta={"model_key": model_key, "latency_ms": latency_ms, "tokens": tokens},
    )
    return ChatResult(user_message=user_msg, model_message=model_msg, tokens=tokens, latency_ms=latency_ms)


# ---------------------------------------------------------------- G2: routing (@mentions + Triage)

@dataclass
class DispatchResult:
    """Aggregate outcome of routing one human message.

    mode is "mentions" (human @-mentions fanned out), "triage" (no mentions, Triage
    decided), "responder" (no mentions — G1 single-model fallback or the channel's
    named default responder), or "none" (the channel's default_responder is explicitly
    "none": the message is recorded, nothing dispatches). Every failure is a durable,
    visible transcript message — never a silent drop.
    """
    user_message: dict
    mode: str = "responder"
    replies: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    blocked: list[dict] = field(default_factory=list)
    triage_decision: dict | None = None


# Gate protocol: callable(model_key) -> dict | None. None means "cannot assess" (the
# dispatch is attempted and any failure surfaces honestly). {"allowed": False, ...}
# means admission denied — the numbers ride along in the visible budget_block message.
GateFn = Callable[[str], dict | None]
# Loader protocol: callable(model_key, context_length) -> None; raises on failure.
LoaderFn = Callable[[str, int], None]

MENTION_SYSTEM_PROMPT = (
    "You are {name}, a named participant in a shared group chat with other models and a human. "
    "You were @-mentioned in the latest message. Answer it directly and concisely, using the "
    "visible transcript as context. Do not claim to have performed actions you did not perform."
)

TRIAGE_SYSTEM_PROMPT = (
    "You are the Triage participant of a group chat. A message arrived with no @-mentions and "
    "must be routed. Decide: fulfill it yourself, or hand it off to a named participant. Respond "
    "with your answer followed by exactly one fenced JSON block, and nothing else in a block:\n"
    "```json\n{\"decision\": \"fulfill\", \"to\": \"\", \"reason\": \"...\"}\n```\n"
    "or, to hand off:\n"
    "```json\n{\"decision\": \"handoff\", \"to\": \"<ParticipantName>\", \"reason\": \"...\"}\n```\n"
    "'to' must be an exact participant name from the roster. Never invent participants."
)


def _persist_error(db_path: Path, channel_id: str, body: str, meta: dict | None = None) -> dict:
    return lcc_db.add_message(db_path, channel_id, author="system", kind="error", body=body, meta=meta or {})


def _persist_blocked(db_path: Path, channel_id: str, model_key: str, decision: dict) -> dict:
    reasons = decision.get("reasons") or ["admission denied"]
    body = f"dispatch to {model_key} blocked by the resource gate: {'; '.join(reasons)}"
    return lcc_db.add_message(
        db_path, channel_id, author="system", kind="budget_block", body=body,
        meta={"model_key": model_key, "admission": decision},
    )


def _system_prompt_for(participant: dict, name: str) -> str:
    persona = (participant.get("persona") or "").strip()
    if persona:
        return persona
    return MENTION_SYSTEM_PROMPT.format(name=name)


def _triage_user_content(text: str, participants: list[dict], transcript: str) -> str:
    roster = ", ".join(p["name"] for p in participants if p.get("name")) or "(empty roster)"
    return (
        f"Roster of participants: {roster}\n\n"
        f"Transcript so far:\n{transcript}\n\n"
        f"Unrouted message to triage: {text}\n\n"
        "Decide fulfill or handoff, then emit exactly one decision block."
    )


def _call(client: Any, model_key: str, system: str, user_content: str,
          max_tokens: int) -> tuple[str, int]:
    return client.chat_with_usage(model_key, system, user_content, max_tokens=max_tokens)


def _resolve_target(participants: list[dict], name: str) -> dict | None:
    for p in participants:
        if p.get("name") == name:
            return p
    return None


def _channel_members(channel: dict) -> set[str] | None:
    """Member names that scope dispatch targets in this channel.

    Returns None when the channel is unrestricted (empty members — the global
    channel's semantics): any registered participant may be dispatched to.
    """
    members = {m.strip() for m in (channel.get("members") or []) if isinstance(m, str) and m.strip()}
    return members or None


def _resolve_responder(participants: list[dict], value: str) -> tuple[dict | None, str | None]:
    """Resolve a channel `default_responder` value to a participant.

    Matches case-insensitively on participant name first, then on model_key.
    Returns (participant, error_message); exactly one of the two is None.
    """
    v = value.strip().lower()
    by_name = [p for p in participants if (p.get("name") or "").lower() == v]
    if len(by_name) == 1:
        return by_name[0], None
    if len(by_name) > 1:
        return None, f"channel default responder {value!r} is ambiguous: {[p['name'] for p in by_name]}"
    by_key = [p for p in participants if (p.get("model_key") or "").lower() == v]
    if len(by_key) == 1:
        return by_key[0], None
    if len(by_key) > 1:
        return None, f"channel default responder {value!r} is ambiguous across model keys"
    return None, f"channel default responder {value!r} does not match any participant"


def _dispatch_one(db_path: Path, channel_id: str, client: Any, participant: dict,
                  text: str, history_limit: int, max_tokens: int,
                  gate: GateFn | None, loader: LoaderFn | None,
                  hop: int, via: str, extra_meta: dict) -> dict:
    """Dispatch one model participant: gate → (load if needed) → call → persist.

    Returns the persisted message (reply, error, or budget_block). Never raises —
    every failure becomes a visible transcript message.
    """
    model_key = (participant.get("model_key") or "").strip()
    name = participant["name"]
    if not model_key:
        return _persist_error(db_path, channel_id, f"participant {name!r} has no model — cannot dispatch",
                              meta={"participant": name})
    if gate is not None:
        try:
            decision = gate(model_key)
        except Exception as exc:
            decision = None
            extra_meta = {**extra_meta, "gate_error": f"{type(exc).__name__}: {exc}"}
        if decision is not None and not decision.get("allowed", False):
            return _persist_blocked(db_path, channel_id, model_key, decision)
    if loader is not None:
        try:
            loader(model_key, max_tokens)
        except Exception as exc:
            return _persist_error(db_path, channel_id, f"could not load {model_key!r} for {name}: {exc}",
                                  meta={"participant": name, "model_key": model_key})
    messages = lcc_db.recent_messages(db_path, channel_id, limit=history_limit)
    transcript = format_transcript(messages, max_messages=history_limit)
    system = _system_prompt_for(participant, name)
    user_content = f"Transcript so far:\n{transcript}\n\nRespond to the latest user message: {text}"
    started = time.monotonic()
    try:
        content, tokens = _call(client, model_key, system, user_content, max_tokens)
    except ClientError as exc:
        error = str(exc)
        return _persist_error(db_path, channel_id, f"{name} dispatch failed: {error}",
                              meta={"participant": name, "model_key": model_key,
                                    "latency_ms": int((time.monotonic() - started) * 1000), **extra_meta})
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        return _persist_error(db_path, channel_id, f"{name} dispatch failed: {error}",
                              meta={"participant": name, "model_key": model_key,
                                    "latency_ms": int((time.monotonic() - started) * 1000), **extra_meta})
    latency_ms = int((time.monotonic() - started) * 1000)
    return lcc_db.add_message(
        db_path, channel_id, author=name, kind="model", body=content or "",
        token_count=tokens, hop=hop,
        meta={"model_key": model_key, "latency_ms": latency_ms, "tokens": tokens,
              "via": via, "hop": hop, **extra_meta},
    )


def dispatch_message(db_path: str | Path, channel_id: str, text: str, *,
                     client: Any = None, fallback_model: str | None = None,
                     max_fan_out: int = 3, max_hops: int = 4,
                     gate: GateFn | None = None, loader: LoaderFn | None = None,
                     max_tokens: int = 2000, system_prompt: str | None = None,
                     history_limit: int = 20, timeout: float | None = None,
                     parent_id: str | None = None) -> DispatchResult:
    """Route a human message through the G2 rules (pivot plan §2.4–2.5).

    - @-mentions → one dispatch per mentioned model participant, run concurrently,
      each gated by the resource admission check (a mention to an unloaded model loads
      it only if admission allows; otherwise a visible budget_block message with numbers).
    - ambiguous / over-cap mentions → a visible error message; routing is never guessed.
    - no mentions → the channel's `default_responder` (G3): "none" records the message
      only; "triage" routes through the Triage participant (fulfill-or-handoff);
      a named participant/model key receives a direct gated dispatch. When the value
      is "triage" and no Triage is designated, the G1 single-responder fallback applies.
    - channels with non-empty `members` scope mention fan-out and triage handoffs:
      a dispatch target outside the member set is a visible error, never a silent drop.
    - `parent_id` threads the user message under a reply target in the same channel.

    The user message is persisted BEFORE any dispatch so a crash leaves an honest record.
    """
    if not isinstance(text, str) or not text.strip():
        raise ChatError(f"message must be a non-empty string, got {text!r}")
    db_path = Path(db_path)
    channel = lcc_db.get_channel(db_path, channel_id)  # raises if the channel does not exist
    if client is None:
        client = LMStudioClient(timeout=timeout) if timeout else LMStudioClient()

    try:
        # G3 threading: reply-to is a real, validated parent_message_id (same channel only).
        user_msg = lcc_db.add_message(db_path, channel_id, author="User", kind="user",
                                      body=text.strip(), parent_message_id=parent_id)
    except lcc_db.DatabaseError as exc:
        raise ChatError(str(exc)) from exc
    participants = lcc_db.list_participants(db_path)
    parse = mentions_mod.parse_mentions(text, participants, max_fan_out=max_fan_out)
    members = _channel_members(channel)

    # --- fan-out cap / ambiguity: loud, never guessed -------------------------
    if parse.fan_out_error:
        result = DispatchResult(user_message=user_msg, mode="mentions")
        result.errors.append(_persist_error(db_path, channel_id, parse.fan_out_error,
                                           meta={"fan_out_error": True}))
        return result
    if parse.ambiguous:
        result = DispatchResult(user_message=user_msg, mode="mentions")
        desc = "; ".join(f"@{a.token} could be {a.candidates}" for a in parse.ambiguous)
        result.errors.append(_persist_error(db_path, channel_id, f"ambiguous mention: {desc}",
                                           meta={"ambiguous": [a.candidates for a in parse.ambiguous]}))
        return result

    # --- no mentions → the channel's default_responder (G3) ------------------
    if not parse.mentions:
        dr = str(channel.get("default_responder") or "triage").strip()
        if dr.lower() == "none":
            # Explicitly configured silence: the message is recorded, nothing dispatches.
            return DispatchResult(user_message=user_msg, mode="none")
        if dr.lower() == "triage":
            triage = next((p for p in participants if p.get("role") == "triage"), None)
            if triage is None:
                if not isinstance(fallback_model, str) or not fallback_model.strip():
                    raise ChatError("no @-mentions and no Triage participant designated, and no fallback_model given")
                cr = post_user_message(db_path, channel_id, text, client=client, model_key=fallback_model,
                                       max_tokens=max_tokens, system_prompt=system_prompt,
                                       history_limit=history_limit, timeout=timeout,
                                       pre_persisted_user_msg=user_msg)
                out = DispatchResult(user_message=user_msg, mode="responder")
                if cr.error is not None:
                    if cr.model_message is not None:
                        out.errors.append(cr.model_message)
                elif cr.model_message is not None:
                    out.replies.append(cr.model_message)
                return out
            return _dispatch_triage(db_path, channel_id, text, client=client, triage=triage,
                                    user_msg=user_msg, participants=participants,
                                    history_limit=history_limit, max_tokens=max_tokens,
                                    max_hops=max_hops, gate=gate, loader=loader,
                                    members=members, channel=channel)
        # Named default responder: a direct gated dispatch, no Triage in the loop.
        target, err = _resolve_responder(participants, dr)
        if target is None:
            result = DispatchResult(user_message=user_msg, mode="responder")
            result.errors.append(_persist_error(db_path, channel_id, err,
                                               meta={"default_responder": dr}))
            return result
        msg = _dispatch_one(db_path, channel_id, client, target, text.strip(),
                            history_limit, max_tokens, gate, loader, 0,
                            "channel_responder", {"channel_default_responder": dr})
        result = DispatchResult(user_message=user_msg, mode="responder")
        if msg["kind"] == "model":
            result.replies.append(msg)
        elif msg["kind"] == "budget_block":
            result.blocked.append(msg)
        else:
            result.errors.append(msg)
        return result

    # --- mention fan-out ---------------------------------------------------
    result = DispatchResult(user_message=user_msg, mode="mentions")
    targets: list[tuple[dict, dict]] = []  # (participant, parsed mention)
    for pm in parse.mentions:
        try:
            mentions_mod.check_hop_budget(mentions_mod.Mention(to=pm.name, kind="question", hop=1), max_hops)
        except mentions_mod.MentionError as exc:
            result.errors.append(_persist_error(db_path, channel_id, str(exc), meta={"mention": pm.name}))
            continue
        participant = _resolve_target(participants, pm.name)
        if participant is None:  # parse only matches registered names; defensive
            result.errors.append(_persist_error(db_path, channel_id, f"participant {pm.name!r} vanished before dispatch",
                                               meta={"mention": pm.name}))
            continue
        if members is not None and participant["name"] not in members:
            # G3 member scoping: a mention of a non-member is a visible error, never dispatched.
            result.errors.append(_persist_error(
                db_path, channel_id,
                f"@{participant['name']} is not a member of #{channel['name']} — mention not dispatched",
                meta={"mention": pm.name, "not_member": True}))
            continue
        targets.append((participant, pm))

    if not targets:
        return result

    workers = min(3, len(targets))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_dispatch_one, db_path, channel_id, client, participant, text.strip(),
                        history_limit, max_tokens, gate, loader, 0, "mention",
                        {"mention_token": pm.token, "mentioner": "User"})
            for participant, pm in targets
        ]
        for fut in futures:
            msg = fut.result()
            if msg["kind"] == "model":
                result.replies.append(msg)
            elif msg["kind"] == "budget_block":
                result.blocked.append(msg)
            else:
                result.errors.append(msg)
    return result


def _dispatch_triage(db_path: Path, channel_id: str, text: str, *, client: Any,
                     triage: dict, user_msg: dict, participants: list[dict], history_limit: int,
                     max_tokens: int, max_hops: int,
                     gate: GateFn | None, loader: LoaderFn | None,
                     members: set[str] | None = None,
                     channel: dict | None = None) -> DispatchResult:
    """Route an unmentioned message through the Triage participant (pivot plan §2.5)."""
    result = DispatchResult(user_message=user_msg, mode="triage")
    messages = lcc_db.recent_messages(db_path, channel_id, limit=history_limit)
    transcript = format_transcript(messages, max_messages=history_limit)
    user_content = _triage_user_content(text.strip(), participants, transcript)
    system = (triage.get("persona") or "").strip() or TRIAGE_SYSTEM_PROMPT
    triage_model = (triage.get("model_key") or "").strip()
    if gate is not None and triage_model:
        try:
            decision = gate(triage_model)
        except Exception:
            decision = None
        if decision is not None and not decision.get("allowed", False):
            result.blocked.append(_persist_blocked(db_path, channel_id, triage_model, decision))
            return result
    if loader is not None and triage_model:
        try:
            loader(triage_model, max_tokens)
        except Exception as exc:
            result.errors.append(_persist_error(db_path, channel_id, f"could not load Triage model {triage_model!r}: {exc}",
                                               meta={"participant": triage["name"]}))
            return result
    started = time.monotonic()
    try:
        content, tokens = _call(client, triage_model or "", system, user_content, max_tokens)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        result.errors.append(_persist_error(db_path, channel_id, f"Triage dispatch failed: {error}",
                                           meta={"participant": triage["name"],
                                                 "latency_ms": int((time.monotonic() - started) * 1000)}))
        return result
    latency_ms = int((time.monotonic() - started) * 1000)

    try:
        visible, decision = mentions_mod.extract_triage_block(content or "")
    except mentions_mod.MentionError as exc:
        # The raw output stays auditable in the error meta — never a silent drop.
        result.errors.append(_persist_error(db_path, channel_id, f"Triage emitted an invalid decision block: {exc}",
                                           meta={"participant": triage["name"], "raw": content or "",
                                                 "latency_ms": latency_ms, "tokens": tokens}))
        return result

    if decision is None:
        result.errors.append(_persist_error(db_path, channel_id,
                                           "Triage did not emit a decision block — message unrouted",
                                           meta={"participant": triage["name"], "raw": content or "",
                                                 "latency_ms": latency_ms, "tokens": tokens}))
        return result

    dec_msg = lcc_db.add_message(
        db_path, channel_id, author=triage["name"], kind="triage_decision",
        body=f"Triage → {decision.decision}"
             + (f" → {decision.to}" if decision.to else "")
             + (f": {decision.reason}" if decision.reason else ""),
        meta={"decision": decision.decision, "to": decision.to, "reason": decision.reason,
              "participant": triage["name"], "model_key": triage.get("model_key"),
              "latency_ms": latency_ms, "tokens": tokens},
    )
    result.triage_decision = dec_msg

    if decision.decision == "fulfill":
        body = (visible or "").strip()
        if body:
            result.replies.append(lcc_db.add_message(
                db_path, channel_id, author=triage["name"], kind="model", body=body,
                token_count=tokens, hop=0,
                meta={"model_key": triage.get("model_key"), "latency_ms": latency_ms,
                      "tokens": tokens, "via": "triage_fulfill"}))
        return result

    # handoff → resolve the target, check the hop budget, dispatch at hop 1
    try:
        target_name = mentions_mod.resolve_triage_handoff(decision, participants)
    except mentions_mod.MentionError as exc:
        result.errors.append(_persist_error(db_path, channel_id, f"Triage handoff unroutable: {exc}",
                                           meta={"participant": triage["name"], "to": decision.to}))
        return result
    target = _resolve_target(participants, target_name)
    if target is None:  # defensive; resolve_triage_handoff already validated
        result.errors.append(_persist_error(db_path, channel_id, f"handoff target {target_name!r} not found",
                                           meta={"to": decision.to}))
        return result
    if members is not None and target_name not in members:
        # G3 member scoping: Triage may not hand off outside the channel's member set.
        chan_name = (channel or {}).get("name", channel_id)
        result.errors.append(_persist_error(
            db_path, channel_id,
            f"Triage handoff target {target_name!r} is not a member of #{chan_name} — not dispatched",
            meta={"to": target_name, "not_member": True}))
        return result
    try:
        mentions_mod.check_hop_budget(mentions_mod.Mention(to=target_name, kind="handoff", hop=1), max_hops)
    except mentions_mod.MentionError as exc:
        result.errors.append(_persist_error(db_path, channel_id, str(exc), meta={"to": target_name}))
        return result
    msg = _dispatch_one(db_path, channel_id, client, target, text.strip(), history_limit,
                        max_tokens, gate, loader, 1, "triage_handoff",
                        {"triage_from": triage["name"], "triage_reason": decision.reason})
    if msg["kind"] == "model":
        result.replies.append(msg)
    elif msg["kind"] == "budget_block":
        result.blocked.append(msg)
    else:
        result.errors.append(msg)
    return result
