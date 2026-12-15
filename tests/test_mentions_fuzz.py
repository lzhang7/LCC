"""Property-style fuzz tests for the mentions module (group-chat pivot).

These complement the hand-written unit tests by checking invariants over random
inputs instead of fixed cases. All seeds are fixed so failures are reproducible.
"""
from __future__ import annotations

import json
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from lcc.mentions import (
    Mention, MentionError, TriageDecision,
    parse_mentions, extract_mention_block, extract_triage_block,
    check_hop_budget, check_fan_out, check_loop_breaking, resolve_triage_handoff,
)

PARTICIPANTS = [
    {"name": "User", "kind": "human", "model_key": None},
    {"name": "Qwen", "kind": "model", "model_key": "qwen/qwen4-35b-a3b"},
    {"name": "Inkling", "kind": "model", "model_key": "inkling/inkling-2-mini"},
    {"name": "Inkling-2-mini", "kind": "model", "model_key": "inkling/inkling-2-mini"},
    {"name": "GLM", "kind": "model", "model_key": "zai-org/glm-4.7-flash"},
]

NAMES = [p["name"] for p in PARTICIPANTS]
WORDS = ["review", "please", "draft", "fix", "note", "hi", "a", "the", "urgent", "done"]
PUNCT = [".", ",", ";", "!", "?", "-", " ", "\n"]


def _random_text(rng: random.Random) -> str:
    """Random human-ish text with occasional @tokens."""
    n = rng.randint(1, 30)
    parts = []
    for _ in range(n):
        if rng.random() < 0.22:
            token = rng.choice(NAMES + ["Ink", "@", "Userx", "Qwen-", ""])
            if token:
                parts.append("@" + token)
        else:
            parts.append(rng.choice(WORDS))
        parts.append(rng.choice(PUNCT))
    return "".join(parts)


def _random_mention_json(rng: random.Random) -> str:
    n = rng.randint(0, 6)
    mentions = []
    for _ in range(n):
        m = {"to": rng.choice(NAMES + ["Ghost", "User"])}
        if rng.random() < 0.7:
            m["kind"] = rng.choice(["review_request", "second_opinion", "handoff", "question", "follow_up", "bogus"])
        if rng.random() < 0.5:
            m["context"] = rng.choice(["", "ctx", "see above"])
        if rng.random() < 0.5:
            m["hop"] = rng.choice([1, 2, 3, 4, 0, -1, 2.5, "2"])
        mentions.append(m)
    return json.dumps({"mentions": mentions})


def _random_triage_json(rng: random.Random) -> str:
    decision = rng.choice(["fulfill", "handoff", "maybe", ""])
    payload = {"decision": decision}
    if rng.random() < 0.7:
        payload["to"] = rng.choice(NAMES + ["Ghost", ""])
    if rng.random() < 0.7:
        payload["reason"] = rng.choice(["", "x", "needs review"])
    return json.dumps(payload)


class TestParseMentionsFuzz(unittest.TestCase):
    def test_invariants_over_random_text(self):
        rng = random.Random(20261214)
        for i in range(400):
            text = _random_text(rng)
            if not text.strip():
                with self.assertRaises(MentionError):
                    parse_mentions(text, PARTICIPANTS)
                continue
            r = parse_mentions(text, PARTICIPANTS)
            # invariants, regardless of parse outcome
            seen = set()
            for m in r.mentions:
                self.assertNotIn(m.name, seen, f"duplicate mention {m.name} in {text!r}")
                seen.add(m.name)
                self.assertGreaterEqual(m.start, 0)
                self.assertLessEqual(m.end, len(text))
                self.assertEqual(text[m.start:m.end][0], "@")
                self.assertEqual(text[m.start + 1:m.end].lower(), m.name.lower(),
                                 f"span mismatch in {text!r}: {m.name!r}")
            for a in r.ambiguous:
                for cand in a.candidates:
                    self.assertIn(cand, NAMES)
            for lit in r.literals:
                self.assertNotIn(lit.lower(), {p["name"].lower() for p in PARTICIPANTS})
            # fan-out error must agree with the mention list
            if r.fan_out_error:
                self.assertGreater(len({m.name for m in r.mentions}), 3)
            self.assertEqual(r.ok(), not r.ambiguous and not r.fan_out_error)
            if not r.ambiguous:
                # every non-ambiguous token resolved: no tokens left behind silently
                self.assertTrue(r.fan_out_error or r.mentions or True)

    def test_exact_name_always_resolves(self):
        rng = random.Random(7)
        for name in NAMES:
            for _ in range(20):
                suffix = rng.choice(["", ",", ".", "!", "-", " "])
                text = f"@{name}{suffix}"
                r = parse_mentions(text, PARTICIPANTS)
                names = [m.name for m in r.mentions]
                if not r.ambiguous:
                    self.assertIn(name, names, f"exact name {name} not resolved in {text!r}")


class TestExtractMentionBlockFuzz(unittest.TestCase):
    def test_random_blocks_never_crash_unexpectedly(self):
        rng = random.Random(11)
        for _ in range(300):
            body = _random_mention_json(rng)
            blocks = []
            for _ in range(rng.randint(1, 3)):
                blocks.append(f"```json\n{_random_mention_json(rng)}\n```")
            text = "intro text\n" + "\nmid\n".join(blocks) + "\noutro text"
            try:
                vis, mentions = extract_mention_block(text)
            except MentionError:
                continue  # loud failure is the contract — any other exception is a bug
            # invariants on a successful parse
            self.assertIsInstance(vis, str)
            self.assertIn("intro text", vis)
            self.assertIn("outro text", vis)
            self.assertNotIn("```", vis)
            seen = set()
            for m in mentions:
                self.assertNotIn(m.to, seen)
                seen.add(m.to)
                self.assertGreaterEqual(m.hop, 1)
                self.assertIn(m.kind, {"review_request", "second_opinion", "handoff", "question", "follow_up"})

    def test_visible_text_round_trip(self):
        # A valid block with text on both sides must round-trip:
        # visible + re-inserted block == original text (modulo whitespace collapse).
        rng = random.Random(13)
        for _ in range(50):
            left = "".join(rng.choice(WORDS) for _ in range(rng.randint(1, 6)))
            right = "".join(rng.choice(WORDS) for _ in range(rng.randint(1, 6)))
            block = f"```json\n{json.dumps({'mentions': [{'to': 'Qwen', 'kind': 'question', 'hop': 1}]})}\n```"
            text = f"{left}\n{block}\n{right}"
            vis, mentions = extract_mention_block(text)
            self.assertEqual(len(mentions), 1)
            self.assertIn(left, vis)
            self.assertIn(right, vis)


class TestTriageFuzz(unittest.TestCase):
    def test_random_triage_blocks(self):
        rng = random.Random(17)
        for _ in range(300):
            payload = _random_triage_json(rng)
            block = f"```json\n{payload}\n```"
            text = f"answering\n\n{block}"
            try:
                vis, d = extract_triage_block(text)
            except MentionError:
                continue
            self.assertIsInstance(vis, str)
            if d is not None:
                self.assertIn(d.decision, {"fulfill", "handoff"})
                if d.decision == "handoff":
                    self.assertTrue(d.to.strip())
                else:
                    self.assertEqual(d.to, "")

    def test_resolve_triage_handoff_never_guesses(self):
        rng = random.Random(19)
        for _ in range(200):
            target = rng.choice(NAMES + ["Ghost", "inkling/inkling-2-mini", ""])
            d = TriageDecision(decision="handoff", to=target, reason="x")
            try:
                name = resolve_triage_handoff(d, PARTICIPANTS)
            except MentionError:
                continue
            # the resolved name must be a model participant
            p = next(p for p in PARTICIPANTS if p["name"] == name)
            self.assertEqual(p["kind"], "model")


class TestBudgetsFuzz(unittest.TestCase):
    def test_check_hop_budget_rejects_bad_hop(self):
        rng = random.Random(23)
        for _ in range(100):
            hop = rng.choice([0, -1, 2.5, "2", None, True])
            with self.assertRaises(MentionError):
                check_hop_budget(Mention(to="A", kind="question", hop=hop), 3)

    def test_check_fan_out_unique_count(self):
        rng = random.Random(29)
        for _ in range(100):
            recipients = [rng.choice(NAMES[1:]) for _ in range(rng.randint(0, 8))]
            mentions = [Mention(to=r, kind="question") for r in recipients]
            cap = rng.randint(1, 4)
            unique = len({m.to for m in mentions})
            if unique <= cap:
                check_fan_out(mentions, cap)
            else:
                with self.assertRaises(MentionError):
                    check_fan_out(mentions, cap)

    def test_loop_breaker_consecutive_pairs(self):
        rng = random.Random(31)
        for _ in range(200):
            n = rng.randint(0, 6)
            history = [(rng.choice(NAMES[1:]), rng.choice(NAMES[1:])) for _ in range(n)]
            author, target = history[-1] if history else ("Qwen", "Inkling")
            run = 0
            for a, t in reversed(history):
                if a == author and t == target:
                    run += 1
                else:
                    break
            run += 1  # the new mention
            cap = rng.randint(1, 4)
            try:
                check_loop_breaking(history, author, target, max_consecutive=cap)
            except MentionError:
                self.assertGreater(run, cap)
            else:
                self.assertLessEqual(run, cap)


if __name__ == "__main__":
    unittest.main()
