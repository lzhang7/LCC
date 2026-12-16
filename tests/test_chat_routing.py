"""Offline tests for the G2 chat routing layer (@mentions + Triage + concurrency).

No LM Studio needed: the client, resource gate, and loader are injected fakes with the
same call signatures as the real components.
"""
from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from lcc import chat as chat_mod
from lcc import db as lcc_db
from lcc.client import ClientError

QWEN = "qwen/qwen4-35b-a3b"
INKLING = "thinkingmachines/inkling-2-mini"


class FakeClient:
    """Routes responses by model key; records every call."""

    def __init__(self, responses=None, default=("ok", 10), fail_models=None, delay=0.0):
        self.responses = responses or {}
        self.default = default
        self.fail_models = fail_models or set()
        self.calls = []
        self.delay = delay
        self._lock = threading.Lock()

    def chat_with_usage(self, model, system, user, max_tokens=2000):
        with self._lock:
            self.calls.append({"model": model, "system": system, "user": user, "max_tokens": max_tokens})
        if self.delay:
            import time as _t
            _t.sleep(self.delay)
        if model in self.fail_models:
            raise ClientError(f"{model} is down")
        if model in self.responses:
            return self.responses[model]
        return self.default


class RecordingGate:
    def __init__(self, allowed_models=()):
        self.allowed = set(allowed_models)
        self.seen = []

    def __call__(self, model_key):
        self.seen.append(model_key)
        if model_key in self.allowed:
            return {"allowed": True, "reasons": ["test"]}
        return {"allowed": False, "reasons": ["swap pressure: 2.2 GB used of 120 GB ceiling"]}


class RecordingLoader:
    def __init__(self, fail_models=()):
        self.loaded = []
        self.fail_models = set(fail_models)

    def __call__(self, model_key, context_length):
        if model_key in self.fail_models:
            raise RuntimeError(f"cannot load {model_key}")
        self.loaded.append((model_key, context_length))


def _tmp_db() -> Path:
    return Path(tempfile.mkdtemp(prefix="lcc-routing-test-")) / "db.sqlite3"


def _channel(db_path) -> str:
    lcc_db.ensure_global_channel(db_path)
    return lcc_db.list_channels(db_path)[0]["id"]


def _add_model_participant(db_path, name, model_key, role="default"):
    return lcc_db.add_participant(db_path, name=name, kind="model", model_key=model_key, role=role)


class TestMentionRouting(unittest.TestCase):
    def test_two_mentions_fan_out_concurrently(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Qwen", QWEN)
        _add_model_participant(db_path, "Inkling", INKLING)
        fake = FakeClient(responses={QWEN: ("qwen says hi", 11), INKLING: ("inkling says hi", 22)}, delay=0.01)
        result = chat_mod.dispatch_message(db_path, cid, "@Qwen and @Inkling weigh in", client=fake)
        self.assertEqual(result.mode, "mentions")
        self.assertEqual(len(result.replies), 2)
        authors = sorted(m["author"] for m in result.replies)
        self.assertEqual(authors, ["Inkling", "Qwen"])
        self.assertEqual(sorted(c["model"] for c in fake.calls), sorted([QWEN, INKLING]))
        # durable: user + both replies
        msgs = lcc_db.list_messages(db_path, cid)
        self.assertEqual([m["kind"] for m in msgs], ["user", "model", "model"])
        # each reply carries routing metadata
        for m in result.replies:
            self.assertEqual(m["meta"]["via"], "mention")
            self.assertEqual(m["meta"]["hop"], 0)

    def test_fan_out_cap_produces_visible_error_no_dispatch(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        for name, key in [("A", "m/a"), ("B", "m/b"), ("C", "m/c"), ("D", "m/d")]:
            _add_model_participant(db_path, name, key)
        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@A @B @C @D", client=fake, max_fan_out=3)
        self.assertEqual(result.mode, "mentions")
        self.assertEqual(len(result.errors), 1)
        self.assertIn("cap", result.errors[0]["body"])
        self.assertEqual(result.replies, [])
        self.assertEqual(fake.calls, [])  # nothing dispatched
        msgs = lcc_db.list_messages(db_path, cid)
        self.assertEqual([m["kind"] for m in msgs], ["user", "error"])

    def test_ambiguous_mention_is_flagged_not_guessed(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Qwen", QWEN)
        _add_model_participant(db_path, "Qwen2", INKLING)
        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@Qw answer this", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("ambiguous", result.errors[0]["body"])
        self.assertEqual(result.replies, [])
        self.assertEqual(fake.calls, [])

    def test_exact_name_match_wins_over_prefix(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Qwen", QWEN)
        _add_model_participant(db_path, "Qwen2", INKLING)
        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@Qwen answer", client=fake)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(result.replies[0]["author"], "Qwen")
        self.assertEqual(fake.calls[0]["model"], QWEN)

    def test_mention_to_human_participant_is_honest_error(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        lcc_db.add_participant(db_path, name="User", kind="human", model_key=None)
        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@User are you there", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("no model", result.errors[0]["body"])
        self.assertEqual(fake.calls, [])

    def test_unknown_at_token_is_literal_and_routes_to_triage_or_responder(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@nobody heard me", client=fake, fallback_model=QWEN)
        self.assertEqual(result.mode, "responder")
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(fake.calls[0]["model"], QWEN)

    def test_no_mentions_no_triage_requires_fallback_model(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        with self.assertRaises(chat_mod.ChatError):
            chat_mod.dispatch_message(db_path, cid, "hello", client=FakeClient())

    def test_one_failing_mention_does_not_sink_the_others(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Qwen", QWEN)
        _add_model_participant(db_path, "Inkling", INKLING)
        fake = FakeClient(fail_models={QWEN})
        result = chat_mod.dispatch_message(db_path, cid, "@Qwen @Inkling", client=fake)
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(result.replies[0]["author"], "Inkling")
        self.assertEqual(len(result.errors), 1)
        self.assertIn("Qwen dispatch failed", result.errors[0]["body"])
        # both are durable in the transcript
        kinds = sorted(m["kind"] for m in lcc_db.list_messages(db_path, cid))
        self.assertEqual(kinds, ["error", "model", "user"])


class TestTriageRouting(unittest.TestCase):
    def _setup(self, triage_model=INKLING):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Triage", triage_model, role="triage")
        _add_model_participant(db_path, "Qwen", QWEN)
        return db_path, cid

    def test_fulfill_persists_decision_and_answer(self):
        db_path, cid = self._setup()
        content = 'Here is the answer.\n```json\n{"decision": "fulfill", "to": "", "reason": "simple question"}\n```'
        fake = FakeClient(responses={INKLING: (content, 30)})
        result = chat_mod.dispatch_message(db_path, cid, "what is 2+2", client=fake)
        self.assertEqual(result.mode, "triage")
        self.assertIsNotNone(result.triage_decision)
        self.assertEqual(result.triage_decision["kind"], "triage_decision")
        self.assertEqual(result.triage_decision["meta"]["decision"], "fulfill")
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(result.replies[0]["author"], "Triage")
        self.assertEqual(result.replies[0]["body"], "Here is the answer.")
        self.assertEqual(result.replies[0]["meta"]["via"], "triage_fulfill")
        # the triage prompt carried the roster
        self.assertIn("Triage", fake.calls[0]["system"])

    def test_handoff_persists_decision_and_target_reply_at_hop_1(self):
        db_path, cid = self._setup()
        content = '```json\n{"decision": "handoff", "to": "Qwen", "reason": "code question"}\n```'
        fake = FakeClient(responses={INKLING: (content, 12), QWEN: ("qwen answers", 50)})
        result = chat_mod.dispatch_message(db_path, cid, "fix my bug", client=fake)
        self.assertEqual(result.triage_decision["meta"]["to"], "Qwen")
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(result.replies[0]["author"], "Qwen")
        self.assertEqual(result.replies[0]["hop"], 1)
        self.assertEqual(result.replies[0]["meta"]["via"], "triage_handoff")
        self.assertEqual(result.replies[0]["meta"]["triage_from"], "Triage")
        kinds = [m["kind"] for m in lcc_db.list_messages(db_path, cid)]
        self.assertEqual(kinds, ["user", "triage_decision", "model"])

    def test_invalid_decision_block_is_loud_with_raw_audit(self):
        db_path, cid = self._setup()
        fake = FakeClient(responses={INKLING: ('```json\n{"decision": "maybe"}\n```', 5)})
        result = chat_mod.dispatch_message(db_path, cid, "hello", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("invalid decision block", result.errors[0]["body"])
        self.assertIn("maybe", result.errors[0]["meta"]["raw"])

    def test_missing_decision_block_is_loud(self):
        db_path, cid = self._setup()
        fake = FakeClient(responses={INKLING: ("I will just answer normally", 5)})
        result = chat_mod.dispatch_message(db_path, cid, "hello", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("did not emit a decision block", result.errors[0]["body"])
        self.assertEqual(result.replies, [])

    def test_handoff_to_unknown_participant_is_loud(self):
        db_path, cid = self._setup()
        content = '```json\n{"decision": "handoff", "to": "Ghost", "reason": "x"}\n```'
        fake = FakeClient(responses={INKLING: (content, 5)})
        result = chat_mod.dispatch_message(db_path, cid, "hello", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("unroutable", result.errors[0]["body"])
        self.assertEqual(result.replies, [])

    def test_triage_dispatch_failure_is_persisted(self):
        db_path, cid = self._setup()
        fake = FakeClient(fail_models={INKLING})
        result = chat_mod.dispatch_message(db_path, cid, "hello", client=fake)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("Triage dispatch failed", result.errors[0]["body"])

    def test_ensure_triage_participant_is_idempotent(self):
        db_path = _tmp_db()
        first = chat_mod.ensure_triage_participant(db_path, INKLING, name="Triage")
        self.assertIsNotNone(first)
        self.assertEqual(first["role"], "triage")
        second = chat_mod.ensure_triage_participant(db_path, QWEN, name="Other")
        self.assertIsNone(second)  # an existing triage is kept; reassignment is a human decision
        roles = [(p["name"], p["role"]) for p in lcc_db.list_participants(db_path)]
        self.assertEqual(roles, [("Triage", "triage")])


class TestResourceGate(unittest.TestCase):
    def test_blocked_mention_produces_budget_block_with_numbers(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Qwen", QWEN)
        _add_model_participant(db_path, "Inkling", INKLING)
        gate = RecordingGate(allowed_models={QWEN})  # Inkling is blocked
        loader = RecordingLoader()
        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@Qwen @Inkling", client=fake, gate=gate, loader=loader)
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(result.replies[0]["author"], "Qwen")
        self.assertEqual(len(result.blocked), 1)
        self.assertEqual(result.blocked[0]["kind"], "budget_block")
        self.assertIn("swap pressure", result.blocked[0]["body"])
        admission = result.blocked[0]["meta"]["admission"]
        self.assertFalse(admission["allowed"])
        # the blocked model was never called nor loaded
        self.assertEqual([c["model"] for c in fake.calls], [QWEN])
        self.assertEqual(loader.loaded, [(QWEN, 2000)])
        self.assertNotIn(INKLING, [k for k, _ in loader.loaded])

    def test_gate_allows_loaded_model_and_loader_runs(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Inkling", INKLING)
        gate = RecordingGate(allowed_models={INKLING})
        loader = RecordingLoader()
        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@Inkling hi", client=fake, gate=gate, loader=loader)
        self.assertEqual(len(result.replies), 1)
        self.assertEqual(loader.loaded, [(INKLING, 2000)])

    def test_gate_exception_does_not_block_dispatch(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Inkling", INKLING)

        def bad_gate(model_key):
            raise RuntimeError("LM Studio unreachable")

        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@Inkling hi", client=fake, gate=bad_gate)
        self.assertEqual(len(result.replies), 1)  # attempted honestly, reply persisted

    def test_loader_failure_is_persisted_as_error(self):
        db_path = _tmp_db()
        cid = _channel(db_path)
        _add_model_participant(db_path, "Inkling", INKLING)
        loader = RecordingLoader(fail_models={INKLING})
        fake = FakeClient()
        result = chat_mod.dispatch_message(db_path, cid, "@Inkling hi", client=fake, loader=loader)
        self.assertEqual(len(result.errors), 1)
        self.assertIn("could not load", result.errors[0]["body"])
        self.assertEqual(fake.calls, [])


class TestRoutingApiEndpoints(unittest.TestCase):
    """Endpoint-level G2 tests via httpx ASGITransport (starlette 0.27's TestClient is
    incompatible with httpx>=0.28 — same pattern as tests/test_chat_api.py)."""

    def setUp(self):
        import asyncio
        import httpx
        from lcc.config import AppConfig
        from lcc.webapp import create_app
        self._asyncio = asyncio
        self._httpx = httpx
        self.tmp = Path(tempfile.mkdtemp(prefix="lcc-routing-api-"))
        self.db_path = self.tmp / "db.sqlite3"
        lcc_db.init_db(self.db_path)
        lcc_db.ensure_global_channel(self.db_path)
        self.app = create_app(AppConfig(), self.db_path, self.tmp / "transcripts", static_dir=None)
        self._orig = chat_mod.LMStudioClient
        # Keep the API tests deterministic: the admission gate must not depend on a live
        # LM Studio. fetch_models raising → gate returns None ("cannot assess") → dispatch
        # proceeds with the injected fake client; load_model is a no-op stub.
        import lcc.resource as resource_mod
        self._res_mod = resource_mod
        self._orig_fetch = resource_mod.fetch_models
        self._orig_load = resource_mod.load_model
        resource_mod.fetch_models = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline test"))
        resource_mod.load_model = lambda *a, **k: {}

    def tearDown(self):
        chat_mod.LMStudioClient = self._orig
        self._res_mod.fetch_models = self._orig_fetch
        self._res_mod.load_model = self._orig_load

    def _inject_fake(self, fake):
        chat_mod.LMStudioClient = lambda **kw: fake

    def _request(self, method, url, json=None):
        async def go():
            async with self._httpx.AsyncClient(
                transport=self._httpx.ASGITransport(app=self.app), base_url="http://testserver"
            ) as client:
                return await client.request(method, url, json=json)
        return self._asyncio.run(go())

    def test_post_mention_message_fans_out_through_api(self):
        lcc_db.add_participant(self.db_path, name="Qwen", kind="model", model_key=QWEN)
        lcc_db.add_participant(self.db_path, name="Inkling", kind="model", model_key=INKLING)
        self._inject_fake(FakeClient(default=("api reply", 9)))
        channels = self._request("GET", "/api/channels").json()
        cid = channels[0]["id"]
        r = self._request("POST", f"/api/channels/{cid}/messages", json={"body": "@Qwen @Inkling hi"})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["mode"], "mentions")
        self.assertEqual(len(data["replies"]), 2)
        self.assertIsNone(data["error"])
        r2 = self._request("GET", "/api/participants")
        self.assertEqual(r2.status_code, 200)
        names = sorted(p["name"] for p in r2.json())
        self.assertEqual(names, ["Inkling", "Qwen"])

    def test_participants_upsert_endpoint(self):
        r = self._request("POST", "/api/participants", json={"name": "Qwen", "kind": "model", "model_key": QWEN})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["name"], "Qwen")
        # idempotent upsert: same name updates rather than duplicating
        r2 = self._request("POST", "/api/participants", json={"name": "Qwen", "kind": "model",
                                                               "model_key": QWEN, "persona": "terse"})
        self.assertEqual(r2.status_code, 200)
        names = [p["name"] for p in self._request("GET", "/api/participants").json()]
        self.assertEqual(names.count("Qwen"), 1)
        # blank name rejected
        r3 = self._request("POST", "/api/participants", json={"name": "  "})
        self.assertEqual(r3.status_code, 400)

    def test_loader_skips_already_resident_model(self):
        """The webapp loader must not call LM Studio's load API for a resident model —
        a redundant load call is rejected (model_load_failed)."""
        import lcc.resource as resource_mod
        self._res_mod.fetch_models = lambda *a, **k: [
            resource_mod.ModelInfo(key=QWEN, size_bytes=1, loaded_instances=[
                resource_mod.LoadedInstance(id="i1", engine="llama.cpp", context_length=32768)])
        ]
        load_calls = []
        self._res_mod.load_model = lambda *a, **k: load_calls.append(a) or {}
        lcc_db.add_participant(self.db_path, name="Qwen", kind="model", model_key=QWEN)
        self._inject_fake(FakeClient(default=("resident reply", 7)))
        cid = self._request("GET", "/api/channels").json()[0]["id"]
        r = self._request("POST", f"/api/channels/{cid}/messages", json={"body": "@Qwen hi"})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(len(data["replies"]), 1)
        self.assertEqual(data["replies"][0]["body"], "resident reply")
        self.assertEqual(load_calls, [])  # resident model was never re-loaded

    def test_gate_block_reports_honest_numbers(self):
        """check_admission's contract: resident_models = loaded models + the requested model
        when not loaded — never the whole catalog. Passing the catalog fabricated a ceiling
        violation and an inflated loaded-count in the block message (audit pass 2026-12-15)."""
        import lcc.resource as resource_mod
        # is_loaded is derived from loaded_instances; qwen+inkling resident, flint not
        catalog = [
            resource_mod.ModelInfo(key=QWEN, size_bytes=37_000_000_000,
                                  loaded_instances=[resource_mod.LoadedInstance(id="q1", engine="llama.cpp", context_length=32768)]),
            resource_mod.ModelInfo(key=INKLING, size_bytes=17_000_000_000,
                                  loaded_instances=[resource_mod.LoadedInstance(id="i1", engine="llama.cpp", context_length=32768)]),
            resource_mod.ModelInfo(key="recursivesi/flint", size_bytes=24_000_000_000, loaded_instances=[]),
        ]
        self._res_mod.fetch_models = lambda *a, **k: catalog
        self._res_mod.collect_memory = lambda *a, **k: resource_mod.MemorySnapshot(
            pages_free=int(50e9 / 16384), swap_used_mb=0.0, physical_bytes=128e9)
        lcc_db.add_participant(self.db_path, name="Flint", kind="model", model_key="recursivesi/flint")
        self._inject_fake(FakeClient(default=("flint reply", 3)))
        cid = self._request("GET", "/api/channels").json()[0]["id"]
        r = self._request("POST", f"/api/channels/{cid}/messages", json={"body": "@Flint hi"})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(len(data["blocked"]), 1)
        body = data["blocked"][0]["body"]
        admission = data["blocked"][0]["meta"]["admission"]
        # honest: the block is the loaded-count cap (3 requested > cap 2), NOT a fabricated
        # ceiling violation (78 GB of catalog sizes is under the 120 GB ceiling)
        self.assertIn("cap is 2", body)
        self.assertNotIn("exceeds hard ceiling", body)
        self.assertEqual(admission["loaded_count"], 3)
        self.assertLess(admission["footprint_gb"], 120.0)

    def test_parent_id_threads_in_g3(self):
        """G3: reply-to is real threading — a same-channel parent persists as
        parent_message_id; a missing/foreign parent is a loud 400, never dropped."""
        self._inject_fake(FakeClient())
        cid = self._request("GET", "/api/channels").json()[0]["id"]
        r1 = self._request("POST", f"/api/channels/{cid}/messages", json={"body": "hello"})
        self.assertEqual(r1.status_code, 200)
        root_id = r1.json()["user_message"]["id"]
        r2 = self._request("POST", f"/api/channels/{cid}/messages",
                          json={"body": "reply", "parent_id": root_id})
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r2.json()["user_message"]["parent_message_id"], root_id)
        r3 = self._request("POST", f"/api/channels/{cid}/messages",
                          json={"body": "reply", "parent_id": "deadbeef"})
        self.assertEqual(r3.status_code, 400)

    def test_post_bare_message_uses_responder_when_no_triage(self):
        self._inject_fake(FakeClient(default=("responder reply", 5)))
        channels = self._request("GET", "/api/channels").json()
        cid = channels[0]["id"]
        r = self._request("POST", f"/api/channels/{cid}/messages", json={"body": "hello", "model": QWEN})
        self.assertEqual(r.status_code, 200)
        data = r.json()
        self.assertEqual(data["mode"], "responder")
        self.assertEqual(len(data["replies"]), 1)


if __name__ == "__main__":
    unittest.main()
