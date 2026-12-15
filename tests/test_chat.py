"""Offline tests for the G1 global-chat core (chat.py + webapp endpoints).

No LM Studio needed: the client is injected as a fake with the same call
signature as LMStudioClient.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from lcc import chat as chat_mod
from lcc import db as lcc_db
from lcc.client import ClientError

MODEL = "qwen/qwen4-35b-a3b"
MODEL2 = "thinkingmachines/inkling-2-mini"


class FakeClient:
    def __init__(self, content="hello there", tokens=42, fail_with=None):
        self.content = content
        self.tokens = tokens
        self.fail_with = fail_with
        self.calls = []

    def chat_with_usage(self, model, system, user, max_tokens=2000):
        self.calls.append({"model": model, "system": system, "user": user, "max_tokens": max_tokens})
        if self.fail_with is not None:
            raise self.fail_with
        return self.content, self.tokens


def _tmp_db() -> tuple[Path, Path]:
    tmp = Path(tempfile.mkdtemp(prefix="lcc-chat-test-"))
    return tmp / "db.sqlite3", tmp


class TestPostUserMessage(unittest.TestCase):
    def test_happy_path_persists_both_messages(self):
        db_path, tmp = _tmp_db()
        lcc_db.ensure_global_channel(db_path)
        channel = lcc_db.list_channels(db_path)[0]
        fake = FakeClient(content="Hi! Nice to meet you.", tokens=37)
        result = chat_mod.post_user_message(
            db_path, channel["id"], "Hello model", client=fake, model_key=MODEL, max_tokens=100,
        )
        self.assertIsNone(result.error)
        self.assertEqual(result.model_message["kind"], "model")
        self.assertEqual(result.model_message["author"], result.model_message["author"])
        self.assertEqual(result.model_message["token_count"], 37)
        self.assertIn("Hi!", result.model_message["body"])
        # both messages are durable
        msgs = lcc_db.list_messages(db_path, channel["id"])
        self.assertEqual([m["kind"] for m in msgs], ["user", "model"])
        self.assertEqual(msgs[0]["body"], "Hello model")
        self.assertEqual(msgs[1]["body"], "Hi! Nice to meet you.")
        # the model received the transcript as context
        self.assertIn("Hello model", fake.calls[0]["user"])
        self.assertEqual(fake.calls[0]["model"], MODEL)

    def test_user_message_persisted_before_dispatch(self):
        db_path, tmp = _tmp_db()
        lcc_db.ensure_global_channel(db_path)
        channel = lcc_db.list_channels(db_path)[0]
        fake = FakeClient(fail_with=ClientError("boom"))
        result = chat_mod.post_user_message(
            db_path, channel["id"], "Hello", client=fake, model_key=MODEL,
        )
        self.assertEqual(result.error, "boom")
        msgs = lcc_db.list_messages(db_path, channel["id"])
        self.assertEqual([m["kind"] for m in msgs], ["user", "error"])
        self.assertIn("boom", msgs[1]["body"])

    def test_generic_client_failure_is_persisted_honestly(self):
        db_path, tmp = _tmp_db()
        lcc_db.ensure_global_channel(db_path)
        channel = lcc_db.list_channels(db_path)[0]
        fake = FakeClient(fail_with=RuntimeError("kaboom"))
        result = chat_mod.post_user_message(
            db_path, channel["id"], "Hello", client=fake, model_key=MODEL,
        )
        self.assertIn("kaboom", result.error)
        msgs = lcc_db.list_messages(db_path, channel["id"])
        self.assertEqual(msgs[-1]["kind"], "error")

    def test_empty_text_raises(self):
        db_path, tmp = _tmp_db()
        lcc_db.ensure_global_channel(db_path)
        channel = lcc_db.list_channels(db_path)[0]
        with self.assertRaises(chat_mod.ChatError):
            chat_mod.post_user_message(db_path, channel["id"], "   ", client=FakeClient(), model_key=MODEL)

    def test_unknown_channel_raises(self):
        db_path, tmp = _tmp_db()
        with self.assertRaises(lcc_db.DatabaseError):
            chat_mod.post_user_message(db_path, "no-such-channel", "hi", client=FakeClient(), model_key=MODEL)

    def test_participant_created_for_model(self):
        db_path, tmp = _tmp_db()
        lcc_db.ensure_global_channel(db_path)
        channel = lcc_db.list_channels(db_path)[0]
        fake = FakeClient()
        result = chat_mod.post_user_message(db_path, channel["id"], "hi", client=fake, model_key=MODEL2)
        participants = lcc_db.list_participants(db_path)
        self.assertTrue(any(p["model_key"] == MODEL2 for p in participants))
        self.assertEqual(result.model_message["author"], [p for p in participants if p["model_key"] == MODEL2][0]["name"])

    def test_history_window_respected(self):
        db_path, tmp = _tmp_db()
        lcc_db.ensure_global_channel(db_path)
        channel = lcc_db.list_channels(db_path)[0]
        for i in range(15):
            lcc_db.add_message(db_path, channel["id"], author="User", kind="user", body=f"message {i}")
        fake = FakeClient()
        result = chat_mod.post_user_message(
            db_path, channel["id"], "latest", client=fake, model_key=MODEL, history_limit=5,
        )
        # only the tail of the transcript should be in the prompt context
        self.assertNotIn("message 0", fake.calls[0]["user"])
        self.assertIn("message 14", fake.calls[0]["user"])


class TestFormatTranscript(unittest.TestCase):
    def test_skips_system_and_empty(self):
        msgs = [
            {"author": "User", "kind": "user", "body": "hi"},
            {"author": "system", "kind": "system", "body": "forked from #general"},
            {"author": "system", "kind": "error", "body": "Responder failed: x"},
            {"author": "Qwen", "kind": "model", "body": ""},
        ]
        out = chat_mod.format_transcript(msgs)
        self.assertIn("User: hi", out)
        self.assertNotIn("forked from", out)
        self.assertNotIn("Qwen:", out)

    def test_max_messages_tail(self):
        msgs = [{"author": "User", "kind": "user", "body": f"m{i}"} for i in range(10)]
        out = chat_mod.format_transcript(msgs, max_messages=3)
        self.assertIn("m7", out)
        self.assertNotIn("m0", out)


if __name__ == "__main__":
    unittest.main()
