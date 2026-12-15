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
    # Trailing hyphens are treated as punctuation/separators (a participant name may
    # contain hyphens, but a trailing one in the raw capture is almost always prose
    # punctuation — e.g. "@Inkling-" at the end of a clause).
    return raw.strip().rstrip(".,;:!?-").strip().lower()


def parse_mentions(text: str, participants: list[dict], max_fan_out: int = 3) -> ParseResult:
    """Parse @-mentions from a human-typed message.

    Rules (§2.4):
    - case-insensitive prefix-match on unique participant names
    - ambiguous matches are flagged, never guessed (the UI shows a disambiguation chip)
    - @-tokens that match no participant are literal text (e.g. prose mentioning @tags)
    - fan-out is capped at max_fan_out unique participants; excess is reported, not silently dropped
    - repeated mentions of the same participant are deduplicated (first occurrence wins)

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
        if not token:
            continue
        # Spans cover the normalized token (plus the leading '@'), not the raw capture:
        # the regex char class can swallow trailing punctuation (e.g. the period in
        # "@Inkling."), which _normalize_token strips — recorded spans must match.
        start = m.start()
        end = m.start() + 1 + len(token)
        # Exact (case-insensitive) name matches win over prefix matches: typing a
        # participant's full name must never be flagged ambiguous just because a
        # longer name shares its prefix (e.g. "@Inkling" vs "Inkling-2-mini").
        exact = [n for n, low in names if low == token]
        if len(exact) == 1:
            candidates = exact
        else:
            candidates = [n for n, low in names if low.startswith(token)]
        if len(candidates) == 1:
            name = candidates[0]
            # A participant mentioned more than once is a single fan-out target —
            # the first occurrence wins (re-mentions stay in the visible text but
            # must not double-dispatch the participant).
            if name not in seen_names:
                result.mentions.append(ParsedMention(token=raw, name=name, start=start, end=end))
                seen_names.add(name)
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


def _extract_fenced_blocks(text: str) -> tuple[str, list[str]]:
    """Strip ALL fenced ```json blocks out of `text`.

    Returns (visible_text, raw_json_list). `visible_text` is everything OUTSIDE the
    blocks, so no model-authored prose is silently dropped: blocks may legitimately
    appear mid-message (quoting, multi-block output), and truncating at the first
    block would be silent data loss — against this module's loud-failure contract.
    """
    blocks = list(FENCED_JSON_RE.finditer(text))
    if not blocks:
        return text, []
    parts: list[str] = []
    raws: list[str] = []
    last_end = 0
    for b in blocks:
        parts.append(text[last_end:b.start()])
        raws.append(b.group(1))
        last_end = b.end()
    parts.append(text[last_end:])
    visible = re.sub(r"\n{3,}", "\n\n", "".join(parts)).strip()
    return visible, raws


def _parse_mention_block_json(raw: str) -> list[Mention]:
    """Validate one fenced JSON block as a mention block, returning its mentions.

    Raises MentionError on any schema violation — loud, never silently swallowed.
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise MentionError(f"mention block is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise MentionError(f"mention block must be a JSON object, got {type(data).__name__}")
    mentions_raw = data.get("mentions")
    if not isinstance(mentions_raw, list):
        raise MentionError("mention block must contain a 'mentions' array")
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
    return mentions


def _parse_triage_block_json(raw: str) -> TriageDecision:
    """Validate one fenced JSON block as a triage decision block.

    Raises MentionError on any schema violation — loud, never silently swallowed.
    """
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
    return TriageDecision(decision=decision, to=to.strip(), reason=reason.strip())


def extract_mention_block(text: str, max_fan_out: int = 3) -> tuple[str, list[Mention]]:
    """Extract fenced JSON mention blocks from a model's output.

    Returns (visible_text, mentions). If no block is present, returns (text, []).
    Mentions from ALL fenced blocks are merged (the fan-out cap applies to the merged
    set of distinct recipients), and visible text is everything outside the blocks —
    mid-message blocks no longer silently drop trailing prose. Raises MentionError if
    any block is present but fails schema validation — the failure is loud, never
    silently swallowed.
    """
    if not isinstance(text, str) or not text.strip():
        raise MentionError(f"text must be a non-empty string, got {text!r}")
    visible, raws = _extract_fenced_blocks(text)
    if not raws:
        return text, []
    mentions: list[Mention] = []
    seen_recipients: set[str] = set()
    for raw in raws:
        for m in _parse_mention_block_json(raw):
            # Fan-out is capped on distinct recipients (§2.4); a repeated target
            # in the merged blocks is a single fan-out target — keep the first
            # occurrence (lowest hop) and drop the duplicate.
            if m.to in seen_recipients:
                continue
            seen_recipients.add(m.to)
            mentions.append(m)
    if len(mentions) > max_fan_out:
        raise MentionError(f"mention fan-out {len(mentions)} unique participants exceeds cap {max_fan_out}")
    return visible, mentions


# ---------------------------------------------------------------- triage decision blocks

@dataclass
class TriageDecision:
    decision: str          # 'fulfill' | 'handoff'
    to: str = ""           # required when decision == 'handoff'
    reason: str = ""


def extract_triage_block(text: str) -> tuple[str, TriageDecision | None]:
    """Extract fenced JSON triage decision blocks from a model's output.

    Returns (visible_text, decision). If no block is present, returns (text, None).
    Raises MentionError if any block is present but fails validation, or if more than
    one block carries a valid decision (ambiguous routing is never guessed).
    """
    if not isinstance(text, str) or not text.strip():
        raise MentionError(f"text must be a non-empty string, got {text!r}")
    visible, raws = _extract_fenced_blocks(text)
    if not raws:
        return text, None
    decisions: list[TriageDecision] = []
    for raw in raws:
        decisions.append(_parse_triage_block_json(raw))
    if len(decisions) > 1:
        raise MentionError(
            f"{len(decisions)} triage decision blocks in one message; routing is ambiguous"
        )
    return visible, decisions[0]


# ---------------------------------------------------------------- budgets & loop-breaking

def check_hop_budget(mention: Mention, max_hops: int) -> None:
    """Raise MentionError if the mention would exceed the chain hop budget."""
    if not isinstance(max_hops, int) or isinstance(max_hops, bool) or max_hops < 1:
        raise MentionError(f"max_hops must be a positive int, got {max_hops!r}")
    if not isinstance(mention.hop, int) or isinstance(mention.hop, bool) or mention.hop < 1:
        raise MentionError(f"mention hop must be a positive int, got {mention.hop!r}")
    if mention.hop > max_hops:
        raise MentionError(f"mention hop {mention.hop} exceeds max_mention_hops ({max_hops})")


def check_fan_out(mentions: list[Mention], max_fan_out: int) -> None:
    """Raise MentionError if the mention fan-out exceeds the cap.

    The cap applies to distinct recipients (§2.4): re-mentioning the same participant
    does not count against the budget.
    """
    unique = {m.to for m in mentions}
    if len(unique) > max_fan_out:
        raise MentionError(f"mention fan-out {len(unique)} unique participants exceeds cap {max_fan_out}")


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
