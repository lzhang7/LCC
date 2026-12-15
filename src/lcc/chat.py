"""Global chat core (group-chat pivot G1) — the transcript IS the database.

Single-model, no mentions yet: a human message is persisted to the channel
transcript, the default responder model is called through the LM Studio client,
and the reply is persisted as a model message. Everything is durable and
addressable — nothing is ephemeral that the user might want to reply to or audit.

The client is injectable so the whole flow is testable offline (a fake client
with the same call signature), which is what the unit tests do.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from . import db as lcc_db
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
        import re
        m = re.match(r"([a-zA-Z]+)", model_key.split("/")[-1])
        name = m.group(1).capitalize() if m else model_key.split("/")[-1]
    participant = lcc_db.add_participant(db_path, name=name, kind="model", model_key=model_key, color=color)
    return participant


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
                      history_limit: int = 20, timeout: float | None = None) -> ChatResult:
    """Persist a user message, dispatch the default responder, persist the reply.

    The user message is persisted BEFORE the call so a crash mid-dispatch leaves
    the transcript honest (the error is also persisted as an error message).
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

    user_msg = lcc_db.add_message(db_path, channel_id, author="User", kind="user", body=text.strip())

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
