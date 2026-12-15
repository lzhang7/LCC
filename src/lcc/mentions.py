"""Mention parsing, structured blocks, hop budgets, and loop-breaking.

Pure functions — no DB, no network, no LM Studio — so the chat-routing logic is
testable offline. The group-chat pivot's three structured inputs live here:

1. Human-typed `@<ParticipantName>` tokens (§2.4 of the pivot plan).
2. Model-authored trailing fenced JSON mention blocks (§2.6).
3. Triage decision blocks (§2.5).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

# kinds a model may use when mentioning another participant
VALID_MENTION_KINDS = {"review_request", "second_opinion", "handoff", "question", "follow_up"}
VALID_TRIAGE_DECISIONS = {"fulfill", "handoff"}

MENTION_TOKEN_RE = re.compile(r"@([A-Za-z0-9][A-Za-z0-9._\-]{0,63})")
FENCED_JSON_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL)


class MentionError(ValueError):
    """Raised when a mention or structured block fails validation."""


# ---------------------------------------------------------------- human-typed @mentions

@dataclass
class ParsedMention:
    token: str          # raw token text after '@'
    name: str           # matched participant name
    start: int
    end: int


@dataclass
class AmbiguousMention:
    token: str
    candidates: list[str]
    start: int
    end: int


@dataclass
class ParseResult:
    mentions: list[ParsedMention] = field(default_factory=list)
    ambiguous: list[AmbiguousMention] = field(default_factory=list)
    literals: list[str] = field(default_factory=list)   # @-tokens that matched no participant
    fan_out_error: str | None = None                     # set when unique mentions exceed the cap

    def ok(self) -> bool:
        return not self.ambiguous and not self.fan_out_error


def _normalize_token(raw: str) -> str:
    return raw.strip().rstrip(".,;:!?").strip().lower()


def parse_mentions(text: str, participants: list[dict], max_fan_out: int = 3) -> ParseResult:
    """Parse @-mentions from a human-typed message.

    Rules (§2.4):
    - case-insensitive prefix-match on unique participant names
    - ambiguous matches are flagged, never guessed (the UI shows a disambiguation chip)
    - @-tokens that match no participant are literal text (e.g. prose mentioning @tags)
    - fan-out is capped at max_fan_out unique participants; excess is reported, not silently dropped

    `participants` is a list of dicts with a "name" key.
    """
    if not isinstance(text, str) or not text.strip():
        raise MentionError(f"text must be a non-empty string, got {text!r}")
    names = [(p["name"], p["name"].lower()) for p in participants if isinstance(p, dict) and p.get("name")]
    result = ParseResult()
    seen_names: set[str] = set()
    for m in MENTION_TOKEN_RE.finditer(text):
        raw = m.group(1)
        token = _normalize_token(raw)
        start, end = m.start(), m.end()
        if not token:
            continue
        candidates = [n for n, low in names if low.startswith(token)]
        if len(candidates) == 1:
            result.mentions.append(ParsedMention(token=raw, name=candidates[0], start=start, end=end))
            seen_names.add(candidates[0])
        elif len(candidates) > 1:
            result.ambiguous.append(AmbiguousMention(token=raw, candidates=candidates, start=start, end=end))
        else:
            result.literals.append(raw)
    if len(seen_names) > max_fan_out:
        result.fan_out_error = (
            f"message mentions {len(seen_names)} distinct participants (cap {max_fan_out}): "
            f"{sorted(seen_names)}"
        )
    return result


# ---------------------------------------------------------------- model-authored blocks

@dataclass
class Mention:
    to: str
    kind: str
    context: str = ""
    hop: int = 1


def _extract_fenced_block(text: str) -> tuple[str, str | None]:
    """Pull the LAST fenced ```json block out of `text`, returning (visible_text, raw_json)."""
    blocks = list(FENCED_JSON_RE.finditer(text))
    if not blocks:
        return text, None
    last = blocks[-1]
    visible = text[: last.start()].rstrip()
    return visible, last.group(1)


def extract_mention_block(text: str, max_fan_out: int = 3) -> tuple[str, list[Mention]]:
    """Extract a trailing fenced JSON mention block from a model's output.

    Returns (visible_text, mentions). If no block is present, returns (text, []).
    Raises MentionError if a block is present but fails schema validation — the failure
    is loud, never silently swallowed.
    """
    if not isinstance(text, str) or not text.strip():
        raise MentionError(f"text must be a non-empty string, got {text!r}")
    visible, raw = _extract_fenced_block(text)
    if raw is None:
        return text, []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MentionError(f"mention block is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise MentionError(f"mention block must be a JSON object, got {type(data).__name__}")
    mentions_raw = data.get("mentions")
    if not isinstance(mentions_raw, list):
        raise MentionError("mention block must contain a 'mentions' array")
    if len(mentions_raw) > max_fan_out:
        raise MentionError(f"mention block fans out {len(mentions_raw)} mentions (cap {max_fan_out})")
    mentions: list[Mention] = []
    for i, item in enumerate(mentions_raw):
        if not isinstance(item, dict):
            raise MentionError(f"mention #{i} must be an object, got {type(item).__name__}")
        to = item.get("to")
        if not isinstance(to, str) or not to.strip():
            raise MentionError(f"mention #{i} requires a non-empty 'to' (participant name)")
        kind = item.get("kind", "review_request")
        if not isinstance(kind, str) or kind not in VALID_MENTION_KINDS:
            raise MentionError(f"mention #{i} has invalid kind {kind!r} (one of {sorted(VALID_MENTION_KINDS)})")
        context = item.get("context", "")
        if not isinstance(context, str):
            raise MentionError(f"mention #{i} 'context' must be a string")
        hop = item.get("hop", 1)
        if not isinstance(hop, int) or isinstance(hop, bool) or hop < 1:
            raise MentionError(f"mention #{i} 'hop' must be a positive int, got {hop!r}")
        mentions.append(Mention(to=to.strip(), kind=kind, context=context, hop=hop))
    return visible, mentions


# ---------------------------------------------------------------- triage decision blocks

@dataclass
class TriageDecision:
    decision: str          # 'fulfill' | 'handoff'
    to: str = ""           # required when decision == 'handoff'
    reason: str = ""


def extract_triage_block(text: str) -> tuple[str, TriageDecision | None]:
    """Extract a trailing fenced JSON triage decision block.

    Returns (visible_text, decision). If no block is present, returns (text, None).
    Raises MentionError if a block is present but fails validation.
    """
    if not isinstance(text, str) or not text.strip():
        raise MentionError(f"text must be a non-empty string, got {text!r}")
    visible, raw = _extract_fenced_block(text)
    if raw is None:
        return text, None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MentionError(f"triage block is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise MentionError(f"triage block must be a JSON object, got {type(data).__name__}")
    decision = data.get("decision")
    if decision not in VALID_TRIAGE_DECISIONS:
        raise MentionError(f"triage block 'decision' must be one of {sorted(VALID_TRIAGE_DECISIONS)}, got {decision!r}")
    to = data.get("to", "")
    reason = data.get("reason", "")
    if not isinstance(to, str):
        raise MentionError("triage block 'to' must be a string")
    if not isinstance(reason, str):
        raise MentionError("triage block 'reason' must be a string")
    if decision == "handoff" and not to.strip():
        raise MentionError("triage block with decision 'handoff' requires a non-empty 'to'")
    if decision == "fulfill":
        to = ""
    return visible, TriageDecision(decision=decision, to=to.strip(), reason=reason.strip())


# ---------------------------------------------------------------- budgets & loop-breaking

def check_hop_budget(mention: Mention, max_hops: int) -> None:
    """Raise MentionError if the mention would exceed the chain hop budget."""
    if not isinstance(max_hops, int) or isinstance(max_hops, bool) or max_hops < 1:
        raise MentionError(f"max_hops must be a positive int, got {max_hops!r}")
    if mention.hop > max_hops:
        raise MentionError(f"mention hop {mention.hop} exceeds max_mention_hops ({max_hops})")


def check_fan_out(mentions: list[Mention], max_fan_out: int) -> None:
    """Raise MentionError if the mention fan-out exceeds the cap."""
    if len(mentions) > max_fan_out:
        raise MentionError(f"mention fan-out {len(mentions)} exceeds cap {max_fan_out}")


def check_loop_breaking(history: list[tuple[str, str]], author: str, target: str,
                        max_consecutive: int = 2) -> None:
    """Raise MentionError if `author` has mentioned `target` too many times consecutively.

    `history` is the ordered list of (author, target) mention pairs, oldest first.
    The check counts the new mention plus the consecutive tail of matching pairs.
    """
    if max_consecutive < 1:
        raise MentionError(f"max_consecutive must be >= 1, got {max_consecutive!r}")
    run = 1
    for a, t in reversed(history):
        if a == author and t == target:
            run += 1
        else:
            break
    if run > max_consecutive:
        raise MentionError(
            f"loop breaker: {author} → {target} mentioned {run}x consecutively (cap {max_consecutive})"
        )


def resolve_triage_handoff(decision: TriageDecision, participants: list[dict]) -> str:
    """Validate a triage handoff target against the participant registry.

    Returns the canonical participant name. Raises MentionError if the target does not
    exist or is not a model participant.
    """
    if decision.decision != "handoff":
        raise MentionError(f"not a handoff decision: {decision.decision!r}")
    names = [(p["name"], (p.get("model_key") or "").lower()) for p in participants
             if isinstance(p, dict) and p.get("name")]
    target = decision.to.strip().lower()
    candidates = [n for n, mk in names if n.lower() == target or (mk and mk == target)]
    if not candidates:
        raise MentionError(f"handoff target {decision.to!r} is not a registered participant")
    if len(candidates) > 1:
        raise MentionError(f"handoff target {decision.to!r} is ambiguous: {candidates}")
    name = candidates[0]
    participant = next(p for p in participants if p.get("name") == name)
    if participant.get("kind") != "model":
        raise MentionError(f"handoff target {name!r} is not a model participant")
    return name
