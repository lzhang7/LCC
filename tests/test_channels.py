"""Offline tests for channels, messages, participants, model_state (group-chat pivot)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from lcc import db as lcc_db


class TestChannelsAndMessages(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "db.sqlite"

    def tearDown(self):
        self._tmp.cleanup()

    def test_global_channel_created_once(self):
        ch1 = lcc_db.ensure_global_channel(self.db_path)
        ch2 = lcc_db.ensure_global_channel(self.db_path)
        self.assertEqual(ch1["id"], ch2["id"])
        self.assertEqual(ch1["kind"], "global")
        self.assertEqual(ch1["name"], "general")
        global_channels = [c for c in lcc_db.list_channels(self.db_path) if c["kind"] == "global"]
        self.assertEqual(len(global_channels), 1)

    def test_create_and_list_channels(self):
        ch = lcc_db.create_channel(self.db_path, "review", "group", members=["User", "Qwen"])
        self.assertEqual(ch["kind"], "group")
        self.assertEqual(ch["members"], ["User", "Qwen"])
        self.assertEqual(ch["default_responder"], "triage")
        listed = lcc_db.list_channels(self.db_path)
        self.assertIn(ch["id"], [c["id"] for c in listed])

    def test_create_channel_rejects_bad_kind(self):
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.create_channel(self.db_path, "bad", "nonsense")

    def test_global_channel_cannot_be_created_via_create_channel(self):
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.create_channel(self.db_path, "evil", "global")

    def test_thread_requires_parent(self):
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.create_channel(self.db_path, "orphan-thread", "thread")

    def test_global_channel_cannot_be_deleted(self):
        ch = lcc_db.ensure_global_channel(self.db_path)
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.delete_channel(self.db_path, ch["id"])

    def test_delete_channel_removes_messages(self):
        ch = lcc_db.create_channel(self.db_path, "temp", "group", members=["User"])
        lcc_db.add_message(self.db_path, ch["id"], "User", "user", "hello")
        lcc_db.delete_channel(self.db_path, ch["id"])
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.get_channel(self.db_path, ch["id"])

    def test_update_channel_members(self):
        ch = lcc_db.create_channel(self.db_path, "review", "group", members=["User"])
        updated = lcc_db.update_channel(self.db_path, ch["id"], members=["User", "Inkling"])
        self.assertEqual(updated["members"], ["User", "Inkling"])

    def test_update_channel_rejects_unknown_field(self):
        ch = lcc_db.create_channel(self.db_path, "review", "group", members=["User"])
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.update_channel(self.db_path, ch["id"], bogus="x")

    def test_fork_channel_creates_thread(self):
        parent = lcc_db.ensure_global_channel(self.db_path)
        msg = lcc_db.add_message(self.db_path, parent["id"], "User", "user", "please review")
        child = lcc_db.fork_channel(self.db_path, parent["id"], name="fork-1", seed_message_id=msg["id"])
        self.assertEqual(child["kind"], "thread")
        self.assertEqual(child["parent_channel_id"], parent["id"])
        self.assertEqual(child["name"], "fork-1")
        msgs = lcc_db.list_messages(self.db_path, child["id"])
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["kind"], "system")
        self.assertEqual(msgs[0]["meta"]["forked_from"], parent["id"])
        self.assertEqual(msgs[0]["meta"]["seed_message_id"], msg["id"])

    def test_fork_channel_rejects_foreign_seed(self):
        parent = lcc_db.ensure_global_channel(self.db_path)
        other = lcc_db.create_channel(self.db_path, "other", "group", members=["User"])
        foreign = lcc_db.add_message(self.db_path, other["id"], "User", "user", "not for you")
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.fork_channel(self.db_path, parent["id"], seed_message_id=foreign["id"])

    def test_add_message_and_list_with_after(self):
        ch = lcc_db.create_channel(self.db_path, "review", "group", members=["User"])
        m1 = lcc_db.add_message(self.db_path, ch["id"], "User", "user", "one")
        m2 = lcc_db.add_message(self.db_path, ch["id"], "Qwen", "model", "two", hop=1, token_count=42)
        self.assertEqual(m2["hop"], 1)
        self.assertEqual(m2["token_count"], 42)
        msgs = lcc_db.list_messages(self.db_path, ch["id"])
        self.assertEqual([m["body"] for m in msgs], ["one", "two"])
        after = lcc_db.list_messages(self.db_path, ch["id"], after=m1["created_at"])
        self.assertEqual([m["body"] for m in after], ["two"])

    def test_add_message_rejects_foreign_parent(self):
        ch = lcc_db.create_channel(self.db_path, "review", "group", members=["User"])
        other = lcc_db.create_channel(self.db_path, "other", "group", members=["User"])
        foreign = lcc_db.add_message(self.db_path, other["id"], "User", "user", "foreign")
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.add_message(self.db_path, ch["id"], "User", "user", "reply", parent_message_id=foreign["id"])

    def test_add_message_rejects_empty_body(self):
        ch = lcc_db.create_channel(self.db_path, "review", "group", members=["User"])
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.add_message(self.db_path, ch["id"], "User", "user", "  ")


class TestParticipantsAndModelState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "db.sqlite"

    def tearDown(self):
        self._tmp.cleanup()

    def test_add_participant_model_requires_key(self):
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.add_participant(self.db_path, "Qwen", "model")

    def test_add_and_get_participant(self):
        p = lcc_db.add_participant(self.db_path, "Qwen", "model", model_key="qwen/qwen4-35b-a3b",
                                  color="#4fc3f7", persona="You are Qwen.")
        self.assertEqual(p["kind"], "model")
        self.assertEqual(p["role"], "default")
        self.assertEqual(lcc_db.get_participant(self.db_path, "Qwen")["model_key"], "qwen/qwen4-35b-a3b")

    def test_only_one_triage_participant(self):
        lcc_db.add_participant(self.db_path, "Triage", "model", model_key="qwen/qwen4-35b-a3b", role="triage")
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.add_participant(self.db_path, "Triage2", "model", model_key="zai-org/glm-4.7-flash", role="triage")

    def test_update_participant_role_triage_unique(self):
        lcc_db.add_participant(self.db_path, "Triage", "model", model_key="qwen/qwen4-35b-a3b", role="triage")
        lcc_db.add_participant(self.db_path, "Qwen", "model", model_key="qwen/qwen4-35b-a3b")
        p = lcc_db.update_participant(self.db_path, "Triage", role="default")
        self.assertEqual(p["role"], "default")
        p = lcc_db.update_participant(self.db_path, "Triage", role="triage")
        self.assertEqual(p["role"], "triage")
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.update_participant(self.db_path, "Qwen", role="triage")

    def test_list_participants_sorted(self):
        lcc_db.add_participant(self.db_path, "Qwen", "model", model_key="qwen/qwen4-35b-a3b")
        lcc_db.add_participant(self.db_path, "Inkling", "model", model_key="inkling/inkling-2-mini")
        names = [p["name"] for p in lcc_db.list_participants(self.db_path)]
        self.assertEqual(names, sorted(names))

    def test_set_model_state_upsert(self):
        s1 = lcc_db.set_model_state(self.db_path, "qwen/qwen4-35b-a3b", load_state="loaded",
                                    context_budget=131072, pinned=True)
        self.assertEqual(s1["load_state"], "loaded")
        self.assertEqual(s1["context_budget"], 131072)
        self.assertTrue(s1["pinned"])
        s2 = lcc_db.set_model_state(self.db_path, "qwen/qwen4-35b-a3b", load_state="idle")
        self.assertEqual(s2["load_state"], "idle")
        self.assertEqual(s2["context_budget"], 131072)
        self.assertTrue(s2["pinned"])

    def test_set_model_state_rejects_bad_load_state(self):
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.set_model_state(self.db_path, "qwen/qwen4-35b-a3b", load_state="asleep")

    def test_set_model_state_rejects_bad_context_budget(self):
        with self.assertRaises(lcc_db.DatabaseError):
            lcc_db.set_model_state(self.db_path, "qwen/qwen4-35b-a3b", context_budget=0)

    def test_list_model_state_sorted(self):
        lcc_db.set_model_state(self.db_path, "qwen/qwen4-35b-a3b", load_state="loaded")
        lcc_db.set_model_state(self.db_path, "zai-org/glm-4.7-flash", load_state="idle")
        keys = [s["model_key"] for s in lcc_db.list_model_state(self.db_path)]
        self.assertEqual(keys, sorted(keys))


if __name__ == "__main__":
    unittest.main()
