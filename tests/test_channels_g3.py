"""Offline tests for G3 channel-aware routing (pivot plan §6 Phase G3).

Covers: per-channel default_responder (none | triage | named participant/model key),
member scoping of mention fan-out and triage handoffs, reply threading via parent_id,
and the G3 API surface (PATCH/DELETE channel, fork, merge-back).

No LM Studio needed: the client is an injected fake, exactly as in test_chat_routing.py.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx

from lcc import chat as chat_mod
from lcc import db as lcc_db
from lcc.client import ClientError
from lcc.config import AppConfig
from lcc.webapp import create_app

QWEN = "qwen/qwen4-35b-a3b"
INKLING = "thinkingmachines/inkling-2-mini"
FLINT = "recursivesi/flint"


class FakeClient:
    """Routes responses by model key; records every call (same pattern as test_chat_routing)."""

    def __init__(self, responses=None, default=("ok", 10), fail_models=None):
        self.responses = responses or {}
        self.default = default
        self.fail_models = fail_models or set()
        self.calls = []
        self._lock = threading.Lock()

    def chat_with_usage(self, model, system, user, max_tokens=2000):
        with self._lock:
            self.calls.append({"model": model, "system": system, "user": user, "max_tokens": max_tokens})
        if model in self.fail_models:
            raise ClientError(f"{model} is down")
        if model in self.responses:
            return self.responses[model]
        return self.default


def _tmp_db() -> Path:
    return Path(tempfile.mkdtemp(prefix="lcc-g3-test-")) / "db.sqlite3"


def _add(db_path, name, model_key, role="default"):
    return lcc_db.add_participant(db_path, name=name, kind="model", model_key=model_key, role=role)


class TestChannelDefaultResponder(unittest.TestCase):
    def setUp(self):
        self.db_path = _tmp_db()
        lcc_db.ensure_global_channel(self.db_path)

    def test_named_responder_dispatches_directly(self):
        _add(self.db_path, "Qwen", QWEN)
        ch = lcc_db.create_channel(self.db_path, "qwen-dm", "dm", members=["Qwen"],
                                    default_responder="Qwen")
        fake = FakeClient(default=("qwen answers", 21))
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "hello there", client=fake)
        self.assertEqual(result.mode, "responder")
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(result.replies[0]["author"], "Qwen")
        self.assertEqual(result.replies[0]["meta"]["via"], "channel_responder")
        self.assertEqual([c["model"] for c in fake.calls], [QWEN])

    def test_responder_can_be_a_model_key(self):
        _add(self.db_path, "Qwen", QWEN)
        ch = lcc_db.create_channel(self.db_path, "by-key", "group", members=["Qwen"],
                                    default_responder=QWEN)
        fake = FakeClient(default=("keyed", 5))
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "hello", client=fake)
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(fake.calls[0]["model"], QWEN)

    def test_responder_none_records_without_dispatching(self):
        _add(self.db_path, "Qwen", QWEN)
        ch = lcc_db.create_channel(self.db_path, "quiet", "group", members=["Qwen"],
                                    default_responder="none")
        fake = FakeClient()
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "notes to self", client=fake)
        self.assertEqual(result.mode, "none")
        self.assertEqual(result.replies, [])
        self.assertEqual(result.errors, [])
        self.assertEqual(fake.calls, [])  # nothing dispatched — explicit silence
        msgs = lcc_db.list_messages(self.db_path, ch["id"])
        self.assertEqual([m["kind"] for m in msgs], ["user"])  # but durable

    def test_unknown_responder_is_a_visible_error(self):
        _add(self.db_path, "Qwen", QWEN)
        ch = lcc_db.create_channel(self.db_path, "bad-responder", "group", members=["Qwen"],
                                    default_responder="Ghost")
        fake = FakeClient()
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "hello", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("does not match any participant", result.errors[0]["body"])
        self.assertEqual(fake.calls, [])
        # the user message is still durable — routing config never loses the record
        msgs = lcc_db.list_messages(self.db_path, ch["id"])
        self.assertEqual([m["kind"] for m in msgs], ["user", "error"])

    def test_triage_responder_still_routes_through_triage(self):
        _add(self.db_path, "Triage", INKLING, role="triage")
        _add(self.db_path, "Qwen", QWEN)
        ch = lcc_db.create_channel(self.db_path, "triaged", "group", members=[],
                                    default_responder="triage")
        content = '```json\n{"decision": "fulfill", "to": "", "reason": "simple"}\n```'
        fake = FakeClient(responses={INKLING: (content, 8)})
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "what is 2+2", client=fake)
        self.assertEqual(result.mode, "triage")
        self.assertEqual(result.triage_decision["meta"]["decision"], "fulfill")


class TestMemberScoping(unittest.TestCase):
    def setUp(self):
        self.db_path = _tmp_db()
        self.cid = lcc_db.ensure_global_channel(self.db_path)["id"]
        _add(self.db_path, "Qwen", QWEN)
        _add(self.db_path, "Inkling", INKLING)

    def test_mention_of_non_member_is_loud_not_dispatched(self):
        ch = lcc_db.create_channel(self.db_path, "qwen-only", "dm", members=["Qwen"])
        fake = FakeClient()
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "@Inkling review this", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("not a member", result.errors[0]["body"])
        self.assertTrue(result.errors[0]["meta"]["not_member"])
        self.assertEqual(result.replies, [])
        self.assertEqual(fake.calls, [])  # never dispatched
        # the user message is durable regardless
        self.assertEqual([m["kind"] for m in lcc_db.list_messages(self.db_path, ch["id"])][0], "user")

    def test_member_mention_still_works_in_scoped_channel(self):
        ch = lcc_db.create_channel(self.db_path, "qwen-only", "dm", members=["Qwen"])
        fake = FakeClient(default=("scoped reply", 4))
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "@Qwen hi", client=fake)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(fake.calls[0]["model"], QWEN)

    def test_empty_members_is_unrestricted(self):
        # global channel semantics: members=[] means any participant may be dispatched to
        fake = FakeClient()
        result = chat_mod.dispatch_message(self.db_path, self.cid, "@Inkling hi", client=fake)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.replies), 1)

    def test_triage_handoff_to_non_member_is_blocked(self):
        _add(self.db_path, "Triage", FLINT, role="triage")
        ch = lcc_db.create_channel(self.db_path, "scoped", "group", members=["Qwen"])
        content = '```json\n{"decision": "handoff", "to": "Inkling", "reason": "not a member"}\n```'
        fake = FakeClient(responses={FLINT: (content, 6)})
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "hello", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("not a member", result.errors[0]["body"])
        self.assertEqual(result.replies, [])
        self.assertEqual([c["model"] for c in fake.calls], [FLINT])  # only triage itself ran

    def test_triage_handoff_to_member_is_dispatched(self):
        _add(self.db_path, "Triage", FLINT, role="triage")
        ch = lcc_db.create_channel(self.db_path, "scoped", "group", members=["Qwen"])
        content = '```json\n{"decision": "handoff", "to": "Qwen", "reason": "code question"}\n```'
        fake = FakeClient(responses={FLINT: (content, 6), QWEN: ("member answers", 9)})
        result = chat_mod.dispatch_message(self.db_path, ch["id"], "hello", client=fake)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(result.replies[0]["author"], "Qwen")


class TestReplyThreading(unittest.TestCase):
    def setUp(self):
        self.db_path = _tmp_db()
        self.cid = lcc_db.ensure_global_channel(self.db_path)["id"]
        _add(self.db_path, "Qwen", QWEN)

    def test_parent_id_threads_user_message(self):
        root = lcc_db.add_message(self.db_path, self.cid, "User", "user", "root question")
        fake = FakeClient()
        result = chat_mod.dispatch_message(self.db_path, self.cid, "follow-up",
                                           client=fake, parent_id=root["id"], fallback_model=QWEN)
        self.assertEqual(result.user_message["parent_message_id"], root["id"])
        # the reply chains under the same root via the transcript ordering
        msgs = lcc_db.list_messages(self.db_path, self.cid)
        self.assertEqual(msgs[0]["id"], root["id"])
        self.assertEqual(msgs[1]["parent_message_id"], root["id"])

    def test_foreign_parent_id_raises(self):
        other = lcc_db.create_channel(self.db_path, "other", "group", members=[])
        foreign = lcc_db.add_message(self.db_path, other["id"], "User", "user", "elsewhere")
        with self.assertRaises(chat_mod.ChatError):
            chat_mod.dispatch_message(self.db_path, self.cid, "cross-channel reply",
                                      client=FakeClient(), parent_id=foreign["id"], fallback_model=QWEN)

    def test_missing_parent_id_raises(self):
        with self.assertRaises(chat_mod.ChatError):
            chat_mod.dispatch_message(self.db_path, self.cid, "reply to nothing",
                                      client=FakeClient(), parent_id="deadbeef", fallback_model=QWEN)


class TestChannelAPIG3(unittest.TestCase):
    """Endpoint-level G3 tests via httpx ASGITransport (same pattern as test_chat_api)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lcc-g3-api-"))
        self.db_path = self.tmp / "db.sqlite3"
        lcc_db.init_db(self.db_path)
        lcc_db.ensure_global_channel(self.db_path)
        self.app = create_app(AppConfig(), self.db_path, self.tmp / "transcripts", static_dir=None)
        self._orig = chat_mod.LMStudioClient
        import lcc.resource as resource_mod
        self._res_mod = resource_mod
        self._orig_fetch = resource_mod.fetch_models
        self._orig_load = resource_mod.load_model
        self._orig_collect = resource_mod.collect_memory
        # deterministic offline: gate cannot assess (fetch raises → fail-open → fake client used)
        resource_mod.fetch_models = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline test"))
        resource_mod.load_model = lambda *a, **k: {}

    def tearDown(self):
        chat_mod.LMStudioClient = self._orig
        self._res_mod.fetch_models = self._orig_fetch
        self._res_mod.load_model = self._orig_load
        self._res_mod.collect_memory = self._orig_collect

    def _inject_fake(self, fake):
        chat_mod.LMStudioClient = lambda **kw: fake

    def _request(self, method, url, json=None):
        async def go():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://testserver"
            ) as client:
                return await client.request(method, url, json=json)
        return asyncio.run(go())

    def test_parent_id_accepted_and_persisted(self):
        """G3: reply-to is real threading now — the old 501 is gone."""
        self._inject_fake(FakeClient())
        cid = self._request("GET", "/api/channels").json()[0]["id"]
        r1 = self._request("POST", f"/api/channels/{cid}/messages", json={"body": "root"})
        self.assertEqual(r1.status_code, 200)
        root_id = r1.json()["user_message"]["id"]
        r2 = self._request("POST", f"/api/channels/{cid}/messages",
                           json={"body": "reply", "parent_id": root_id})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["user_message"]["parent_message_id"], root_id)
        # foreign parent → loud 400, never a silent drop
        other = self._request("POST", "/api/channels", json={"name": "other", "kind": "group"})
        other_id = other.json()["id"]
        r3 = self._request("POST", f"/api/channels/{other_id}/messages",
                           json={"body": "x", "parent_id": root_id})
        self.assertEqual(r3.status_code, 400)

    def test_patch_channel_updates_routing_fields(self):
        lcc_db.add_participant(self.db_path, name="Qwen", kind="model", model_key=QWEN)
        ch = self._request("POST", "/api/channels",
                           json={"name": "qwen-dm", "kind": "dm", "members": []}).json()
        r = self._request("PATCH", f"/api/channels/{ch['id']}",
                          json={"members": ["Qwen"], "default_responder": "Qwen",
                                "mention_policy": "deny"})
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["members"], ["Qwen"])
        self.assertEqual(data["default_responder"], "Qwen")
        self.assertEqual(data["mention_policy"], "deny")

    def test_patch_channel_rejects_bad_responder_and_policy(self):
        ch = self._request("POST", "/api/channels", json={"name": "g", "kind": "group"}).json()
        r = self._request("PATCH", f"/api/channels/{ch['id']}", json={"default_responder": "Ghost"})
        self.assertEqual(r.status_code, 400)
        r2 = self._request("PATCH", f"/api/channels/{ch['id']}", json={"mention_policy": "sometimes"})
        self.assertEqual(r2.status_code, 400)
        r3 = self._request("PATCH", "/api/channels/nope", json={"name": "x"})
        self.assertEqual(r3.status_code, 404)

    def test_channel_default_responder_routes_via_api(self):
        """G3 exit criterion shape: a 1:1 channel with a named responder answers it."""
        lcc_db.add_participant(self.db_path, name="Qwen", kind="model", model_key=QWEN)
        self._inject_fake(FakeClient(default=("dm reply", 7)))
        ch = self._request("POST", "/api/channels",
                           json={"name": "qwen-dm", "kind": "dm", "members": ["Qwen"]}).json()
        self._request("PATCH", f"/api/channels/{ch['id']}", json={"default_responder": "Qwen"})
        r = self._request("POST", f"/api/channels/{ch['id']}/messages", json={"body": "hello"})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["mode"], "responder")
        self.assertEqual(len(data["replies"]), 1)
        self.assertEqual(data["replies"][0]["body"], "dm reply")
        self.assertEqual(data["replies"][0]["meta"]["via"], "channel_responder")

    def test_delete_channel_endpoint(self):
        ch = self._request("POST", "/api/channels", json={"name": "temp", "kind": "group"}).json()
        r = self._request("DELETE", f"/api/channels/{ch['id']}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._request("GET", f"/api/channels/{ch['id']}").status_code, 404)
        # the global channel is protected
        gid = self._request("GET", "/api/channels").json()[0]["id"]
        self.assertEqual(self._request("DELETE", f"/api/channels/{gid}").status_code, 400)

    def test_delete_parent_with_threads_is_refused(self):
        # use a group channel as the parent — the global channel is protected for other reasons
        gid = self._request("POST", "/api/channels", json={"name": "parent", "kind": "group"}).json()["id"]
        root = lcc_db.add_message(self.db_path, gid, "User", "user", "seed me")
        fork = self._request("POST", f"/api/channels/{gid}/fork",
                             json={"seed_message_id": root["id"]}).json()
        r = self._request("DELETE", f"/api/channels/{gid}")
        self.assertEqual(r.status_code, 400)
        self.assertIn("thread", r.json()["detail"])
        # after deleting the child, the parent deletes cleanly
        self.assertEqual(self._request("DELETE", f"/api/channels/{fork['id']}").status_code, 200)
        self.assertEqual(self._request("DELETE", f"/api/channels/{gid}").status_code, 200)

    def test_fork_endpoint_creates_thread(self):
        gid = self._request("GET", "/api/channels").json()[0]["id"]
        root = lcc_db.add_message(self.db_path, gid, "User", "user", "seed me")
        r = self._request("POST", f"/api/channels/{gid}/fork",
                          json={"name": "fork-1", "seed_message_id": root["id"]})
        self.assertEqual(r.status_code, 200, r.text)
        ch = r.json()
        self.assertEqual(ch["kind"], "thread")
        self.assertEqual(ch["parent_channel_id"], gid)
        self.assertEqual(ch["name"], "fork-1")
        # foreign seed → 400
        other = self._request("POST", "/api/channels", json={"name": "o", "kind": "group"}).json()
        foreign = lcc_db.add_message(self.db_path, other["id"], "User", "user", "x")
        r2 = self._request("POST", f"/api/channels/{gid}/fork", json={"seed_message_id": foreign["id"]})
        self.assertEqual(r2.status_code, 400)

    def test_merge_endpoint_posts_summary_to_parent(self):
        gid = self._request("GET", "/api/channels").json()[0]["id"]
        thread = self._request("POST", "/api/channels", json={"name": "th", "kind": "thread",
                                                              "members": []})
        # thread kind requires a parent — create via fork instead
        self.assertEqual(thread.status_code, 400)
        root = lcc_db.add_message(self.db_path, gid, "User", "user", "seed")
        child = self._request("POST", f"/api/channels/{gid}/fork", json={}).json()
        r = self._request("POST", f"/api/channels/{child['id']}/merge",
                          json={"body": "summary: the experiment concluded X"})
        self.assertEqual(r.status_code, 200, r.text)
        parent_msgs = self._request("GET", f"/api/channels/{gid}/messages").json()
        self.assertEqual(parent_msgs[-1]["kind"], "system")
        self.assertEqual(parent_msgs[-1]["meta"]["merged_from"], child["id"])
        child_msgs = self._request("GET", f"/api/channels/{child['id']}/messages").json()
        self.assertIn("merged back", child_msgs[-1]["body"])
        # non-thread channels cannot merge back
        group = self._request("POST", "/api/channels", json={"name": "g", "kind": "group"}).json()
        r2 = self._request("POST", f"/api/channels/{group['id']}/merge", json={"body": "x"})
        self.assertEqual(r2.status_code, 400)
        # empty summary → 400
        r3 = self._request("POST", f"/api/channels/{child['id']}/merge", json={"body": "   "})
        self.assertEqual(r3.status_code, 400)


if __name__ == "__main__":
    unittest.main()