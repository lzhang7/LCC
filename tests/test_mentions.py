"""Offline tests for mention parsing, structured blocks, hop budgets, loop-breaking (group-chat pivot)."""
from __future__ import annotations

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
]


class TestParseMentions(unittest.TestCase):
    def test_single_mention(self):
        r = parse_mentions("@Qwen, review this", PARTICIPANTS)
        self.assertEqual([m.name for m in r.mentions], ["Qwen"])
        self.assertEqual(r.ambiguous, [])
        self.assertTrue(r.ok())

    def test_case_insensitive(self):
        r = parse_mentions("@qwen, review this", PARTICIPANTS)
        self.assertEqual([m.name for m in r.mentions], ["Qwen"])

    def test_prefix_match_exact(self):
        r = parse_mentions("@Inkling-2-mini, please", PARTICIPANTS)
        self.assertEqual([m.name for m in r.mentions], ["Inkling-2-mini"])

    def test_ambiguous_prefix_flagged_not_guessed(self):
        # "@Ink" is a genuine ambiguous prefix of both Inkling and Inkling-2-mini
        r = parse_mentions("@Ink, please", PARTICIPANTS)
        self.assertEqual(r.mentions, [])
        self.assertEqual(len(r.ambiguous), 1)
        self.assertEqual(sorted(r.ambiguous[0].candidates), ["Inkling", "Inkling-2-mini"])
        self.assertFalse(r.ok())

    def test_exact_name_match_wins_over_prefix(self):
        # Regression: typing a participant's full name must resolve exactly, even
        # when another participant's name shares that prefix (Inkling-2-mini).
        r = parse_mentions("@Inkling, please", PARTICIPANTS)
        self.assertEqual([m.name for m in r.mentions], ["Inkling"])
        self.assertEqual(r.ambiguous, [])
        self.assertTrue(r.ok())

    def test_span_excludes_trailing_punctuation(self):
        # Regression: the mention regex char class swallows trailing '.'/'-' captures;
        # recorded spans must point at the normalized token (plus the leading '@').
        text = "hey @Inkling-2-mini. ok"
        r = parse_mentions(text, PARTICIPANTS)
        self.assertEqual(len(r.mentions), 1)
        m = r.mentions[0]
        self.assertEqual(text[m.start:m.end], "@Inkling-2-mini")

    def test_literal_at_token_is_not_a_mention(self):
        r = parse_mentions("don't worry, @everything is fine", PARTICIPANTS)
        self.assertEqual(r.mentions, [])
        self.assertEqual(r.ambiguous, [])
        self.assertEqual(r.literals, ["everything"])

    def test_fan_out_cap_reported(self):
        r = parse_mentions("@Qwen @Inkling-2-mini @User", PARTICIPANTS, max_fan_out=2)
        self.assertIsNotNone(r.fan_out_error)
        self.assertIn("3", r.fan_out_error)
        self.assertFalse(r.ok())

    def test_fan_out_within_cap_ok(self):
        r = parse_mentions("@Qwen @User", PARTICIPANTS, max_fan_out=2)
        self.assertIsNone(r.fan_out_error)
        self.assertTrue(r.ok())

    def test_empty_text_raises(self):
        with self.assertRaises(MentionError):
            parse_mentions("   ", PARTICIPANTS)

    def test_repeated_mention_dedupes(self):
        # Regression: re-mentioning the same participant must not double-dispatch it.
        r = parse_mentions("@Qwen @Qwen, review", PARTICIPANTS)
        self.assertEqual([m.name for m in r.mentions], ["Qwen"])
        r2 = parse_mentions("@Qwen @User @Qwen", PARTICIPANTS)
        self.assertEqual([m.name for m in r2.mentions], ["Qwen", "User"])


class TestExtractMentionBlock(unittest.TestCase):
    def test_no_block_returns_text_and_empty(self):
        vis, ms = extract_mention_block("just a plain message")
        self.assertEqual(vis, "just a plain message")
        self.assertEqual(ms, [])

    def test_block_stripped_from_visible_text(self):
        text = "Here is my review.\n\n```json\n{\"mentions\": [{\"to\": \"Inkling\", \"kind\": \"review_request\", \"context\": \"see above\", \"hop\": 1}]}\n```"
        vis, ms = extract_mention_block(text)
        self.assertEqual(vis, "Here is my review.")
        self.assertEqual(len(ms), 1)
        self.assertEqual(ms[0].to, "Inkling")
        self.assertEqual(ms[0].kind, "review_request")
        self.assertEqual(ms[0].context, "see above")
        self.assertEqual(ms[0].hop, 1)

    def test_multiple_mentions(self):
        text = "```json\n{\"mentions\": [{\"to\": \"Inkling\", \"kind\": \"question\", \"hop\": 1}, {\"to\": \"Qwen\", \"kind\": \"second_opinion\", \"hop\": 2}]}\n```"
        vis, ms = extract_mention_block(text)
        self.assertEqual([m.to for m in ms], ["Inkling", "Qwen"])
        self.assertEqual(ms[1].hop, 2)

    def test_invalid_json_raises(self):
        with self.assertRaises(MentionError):
            extract_mention_block("```json\n{not json}\n```")

    def test_missing_mentions_key_raises(self):
        with self.assertRaises(MentionError):
            extract_mention_block("```json\n{\"foo\": 1}\n```")

    def test_invalid_kind_raises(self):
        with self.assertRaises(MentionError):
            extract_mention_block("```json\n{\"mentions\": [{\"to\": \"Inkling\", \"kind\": \"bogus\"}]}\n```")

    def test_missing_to_raises(self):
        with self.assertRaises(MentionError):
            extract_mention_block("```json\n{\"mentions\": [{\"kind\": \"question\"}]}\n```")

    def test_bad_hop_raises(self):
        with self.assertRaises(MentionError):
            extract_mention_block("```json\n{\"mentions\": [{\"to\": \"Inkling\", \"hop\": 0}]}\n```")

    def test_fan_out_cap_raises(self):
        text = "```json\n{\"mentions\": [{\"to\": \"A\"}, {\"to\": \"B\"}, {\"to\": \"C\"}, {\"to\": \"D\"}]}\n```"
        with self.assertRaises(MentionError):
            extract_mention_block(text, max_fan_out=3)

    def test_mid_text_block_preserves_trailing_prose(self):
        # Regression: a block appearing mid-message used to silently drop everything
        # after it (visible text was truncated at the first block).
        text = "intro\n```json\n{\"mentions\": [{\"to\": \"Qwen\"}]}\n```\noutro text that matters"
        vis, ms = extract_mention_block(text)
        self.assertEqual([m.to for m in ms], ["Qwen"])
        self.assertIn("intro", vis)
        self.assertIn("outro text that matters", vis)

    def test_multiple_blocks_merged(self):
        # Regression: with two mention blocks, only the last was parsed and the first
        # block's mentions were silently lost. All blocks must merge, cap on the total.
        text = ("```json\n{\"mentions\": [{\"to\": \"Qwen\"}]}\n```\nmid\n"
                "```json\n{\"mentions\": [{\"to\": \"Inkling\"}]}\n```")
        vis, ms = extract_mention_block(text)
        self.assertEqual(sorted(m.to for m in ms), ["Inkling", "Qwen"])
        self.assertIn("mid", vis)
        self.assertNotIn("```", vis)

    def test_merged_fan_out_cap_applies_to_unique_recipients(self):
        text = ("```json\n{\"mentions\": [{\"to\": \"Qwen\"}]}\n```\n"
                "```json\n{\"mentions\": [{\"to\": \"Inkling\"}, {\"to\": \"User\"}]}\n```")
        with self.assertRaises(MentionError):
            extract_mention_block(text, max_fan_out=2)

    def test_duplicate_recipient_counted_once(self):
        # Regression: the fan-out cap applies to distinct recipients, not mention count.
        text = "```json\n{\"mentions\": [{\"to\": \"Qwen\"}, {\"to\": \"Qwen\", \"kind\": \"question\"}]}\n```"
        vis, ms = extract_mention_block(text, max_fan_out=2)
        self.assertEqual([m.to for m in ms], ["Qwen"])

    def test_duplicate_recipient_does_not_exceed_cap(self):
        text = "```json\n{\"mentions\": [{\"to\": \"Qwen\"}, {\"to\": \"Qwen\"}, {\"to\": \"Inkling\"}]}\n```"
        vis, ms = extract_mention_block(text, max_fan_out=2)
        self.assertEqual(sorted(m.to for m in ms), ["Inkling", "Qwen"])


class TestExtractTriageBlock(unittest.TestCase):
    def test_no_block(self):
        vis, d = extract_triage_block("plain answer")
        self.assertEqual(vis, "plain answer")
        self.assertIsNone(d)

    def test_fulfill(self):
        vis, d = extract_triage_block("Answering now.\n\n```json\n{\"decision\": \"fulfill\", \"reason\": \"trivial\"}\n```")
        self.assertEqual(vis, "Answering now.")
        self.assertEqual(d.decision, "fulfill")
        self.assertEqual(d.to, "")

    def test_handoff(self):
        vis, d = extract_triage_block("Handing off.\n\n```json\n{\"decision\": \"handoff\", \"to\": \"Inkling\", \"reason\": \"second opinion\"}\n```")
        self.assertEqual(vis, "Handing off.")
        self.assertEqual(d.decision, "handoff")
        self.assertEqual(d.to, "Inkling")
        self.assertEqual(d.reason, "second opinion")

    def test_handoff_requires_to(self):
        with self.assertRaises(MentionError):
            extract_triage_block("```json\n{\"decision\": \"handoff\"}\n```")

    def test_invalid_decision_raises(self):
        with self.assertRaises(MentionError):
            extract_triage_block("```json\n{\"decision\": \"delegate\"}\n```")

    def test_invalid_json_raises(self):
        with self.assertRaises(MentionError):
            extract_triage_block("```json\n{oops}\n```")

    def test_multiple_decision_blocks_raise(self):
        # Regression: two valid decision blocks used to silently keep only the last;
        # ambiguous routing must be loud, never guessed.
        text = ("```json\n{\"decision\": \"fulfill\", \"reason\": \"a\"}\n```\n"
                "```json\n{\"decision\": \"handoff\", \"to\": \"Qwen\", \"reason\": \"b\"}\n```")
        with self.assertRaises(MentionError):
            extract_triage_block(text)

    def test_mid_text_block_preserves_trailing_prose(self):
        text = "intro\n```json\n{\"decision\": \"fulfill\", \"reason\": \"a\"}\n```\noutro matters"
        vis, d = extract_triage_block(text)
        self.assertIsNotNone(d)
        self.assertIn("intro", vis)
        self.assertIn("outro matters", vis)


class TestBudgetsAndLoopBreaking(unittest.TestCase):
    def test_hop_budget_ok(self):
        check_hop_budget(Mention(to="Inkling", kind="question", hop=2), max_hops=4)

    def test_hop_budget_rejects_non_positive_hop(self):
        # Regression: hop 0 (or junk) must not slip past the hop budget.
        with self.assertRaises(MentionError):
            check_hop_budget(Mention(to="A", kind="question", hop=0), 3)
        with self.assertRaises(MentionError):
            check_hop_budget(Mention(to="A", kind="question", hop=2.5), 3)

    def test_hop_budget_blocked(self):
        with self.assertRaises(MentionError):
            check_hop_budget(Mention(to="Inkling", kind="question", hop=5), max_hops=4)

    def test_fan_out_ok(self):
        check_fan_out([Mention(to="A", kind="question")], 3)

    def test_fan_out_counts_unique_recipients(self):
        # Regression: repeated recipients must not count against the cap.
        check_fan_out([Mention(to="A", kind="question"), Mention(to="A", kind="question"),
                       Mention(to="B", kind="question")], 2)

    def test_fan_out_blocked_unique(self):
        with self.assertRaises(MentionError):
            check_fan_out([Mention(to="A", kind="question"), Mention(to="A", kind="question"),
                           Mention(to="B", kind="question"), Mention(to="C", kind="question")], 2)

    def test_fan_out_blocked(self):
        with self.assertRaises(MentionError):
            check_fan_out([Mention(to=str(i), kind="question") for i in range(4)], 3)

    def test_loop_breaking_allows_two(self):
        history = [("Qwen", "Inkling"), ("Inkling", "Qwen")]
        check_loop_breaking(history, "Qwen", "Inkling", max_consecutive=2)

    def test_loop_breaking_blocks_third(self):
        history = [("Qwen", "Inkling"), ("Qwen", "Inkling")]
        with self.assertRaises(MentionError):
            check_loop_breaking(history, "Qwen", "Inkling", max_consecutive=2)

    def test_loop_breaking_ignores_unrelated_history(self):
        history = [("Qwen", "Inkling"), ("Qwen", "GLM")]
        check_loop_breaking(history, "Qwen", "Inkling", max_consecutive=2)


class TestResolveTriageHandoff(unittest.TestCase):
    def test_handoff_to_model(self):
        d = TriageDecision(decision="handoff", to="Inkling", reason="needs review")
        self.assertEqual(resolve_triage_handoff(d, PARTICIPANTS), "Inkling")

    def test_handoff_by_model_key(self):
        d = TriageDecision(decision="handoff", to="qwen/qwen4-35b-a3b")
        self.assertEqual(resolve_triage_handoff(d, PARTICIPANTS), "Qwen")

    def test_handoff_to_human_raises(self):
        d = TriageDecision(decision="handoff", to="User")
        with self.assertRaises(MentionError):
            resolve_triage_handoff(d, PARTICIPANTS)

    def test_handoff_to_unknown_raises(self):
        d = TriageDecision(decision="handoff", to="NoSuchModel")
        with self.assertRaises(MentionError):
            resolve_triage_handoff(d, PARTICIPANTS)

    def test_non_handoff_raises(self):
        d = TriageDecision(decision="fulfill", reason="done")
        with self.assertRaises(MentionError):
            resolve_triage_handoff(d, PARTICIPANTS)


if __name__ == "__main__":
    unittest.main()
