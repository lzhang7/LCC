"""Endpoint-level tests for the G1 global-chat API (offline, fake client)."""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx

from lcc import chat as chat_mod
from lcc import db as lcc_db
from lcc.client import ClientError
from lcc.config import AppConfig
from lcc.webapp import create_app

MODEL = "qwen/qwen4-35b-a3b"


class FakeClient:
    def __init__(self, content="reply text", tokens=11):
        self.content = content
        self.tokens = tokens

    def chat_with_usage(self, model, system, user, max_tokens=2000):
        return self.content, self.tokens


class ChatAPITestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lcc-api-test-"))
        self.db_path = self.tmp / "db.sqlite3"
        lcc_db.init_db(self.db_path)
        lcc_db.ensure_global_channel(self.db_path)
        self.config = AppConfig()  # empty roles → chat falls back to the default model
        self.app = create_app(self.config, self.db_path, self.tmp / "transcripts", static_dir=None)
        self._orig = chat_mod.LMStudioClient

    def tearDown(self):
        chat_mod.LMStudioClient = self._orig

    def _inject_fake(self, fake):
        chat_mod.LMStudioClient = lambda **kw: fake

    def _request(self, method, url, json=None):
        """Drive the app in-process via httpx ASGITransport (starlette 0.27's TestClient
        is incompatible with httpx>=0.28)."""
        async def go():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url="http://testserver"
            ) as client:
                return await client.request(method, url, json=json)
        return asyncio.run(go())

    def get(self, url):
        return self._request("GET", url)

    def post(self, url, json=None):
        return self._request("POST", url, json=json)


class TestChatAPI(ChatAPITestBase):
    def test_global_chat_round_trip(self):
        self._inject_fake(FakeClient())
        global_id = lcc_db.list_channels(self.db_path)[0]["id"]
        resp = self.post(f"/api/channels/{global_id}/messages", json={"body": "hello"})
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["user_message"]["kind"], "user")
        self.assertEqual(data["model_message"]["kind"], "model")
        self.assertEqual(data["model_message"]["body"], "reply text")
        self.assertIsNone(data["error"])
        resp = self.get(f"/api/channels/{global_id}/messages")
        self.assertEqual(resp.status_code, 200)
        bodies = [m["body"] for m in resp.json()]
        self.assertIn("hello", bodies)
        self.assertIn("reply text", bodies)

    def test_message_persists_user_even_on_failure(self):
        class FailClient:
            def chat_with_usage(self, model, system, user, max_tokens=2000):
                raise ClientError("boom")

        self._inject_fake(FailClient())
        global_id = lcc_db.list_channels(self.db_path)[0]["id"]
        resp = self.post(f"/api/channels/{global_id}/messages", json={"body": "hello"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        # G2 contract: data["error"] is the visible error message body (contains the raw failure)
        self.assertIn("boom", data["error"])
        # G2 contract: failures surface in data["errors"]; model_message is None when no reply
        self.assertEqual(data["model_message"], None)
        self.assertEqual(data["errors"][0]["kind"], "error")
        msgs = lcc_db.list_messages(self.db_path, global_id)
        self.assertEqual([m["kind"] for m in msgs], ["user", "error"])

    def test_empty_body_rejected(self):
        self._inject_fake(FakeClient())
        global_id = lcc_db.list_channels(self.db_path)[0]["id"]
        resp = self.post(f"/api/channels/{global_id}/messages", json={"body": "   "})
        self.assertEqual(resp.status_code, 400)

    def test_unknown_channel_404(self):
        self._inject_fake(FakeClient())
        resp = self.post("/api/channels/nope/messages", json={"body": "hi"})
        self.assertEqual(resp.status_code, 404)

    def test_create_and_list_channels(self):
        resp = self.post("/api/channels", json={"name": "review", "kind": "group", "members": ["User", "Qwen"]})
        self.assertEqual(resp.status_code, 200, resp.text)
        channel = resp.json()
        self.assertEqual(channel["kind"], "group")
        resp = self.get("/api/channels")
        self.assertEqual(resp.status_code, 200)
        kinds = [c["kind"] for c in resp.json()]
        self.assertIn("group", kinds)
        self.assertIn("global", kinds)

    def test_create_channel_rejects_bad_kind(self):
        resp = self.post("/api/channels", json={"name": "x", "kind": "bogus"})
        self.assertEqual(resp.status_code, 400)

    def test_models_endpoint_degrades_gracefully(self):
        # LM Studio may or may not be reachable; this endpoint must never 500 either way.
        resp = self.get("/api/models")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("models", data)
        self.assertIn("model_state", data)


if __name__ == "__main__":
    unittest.main()
