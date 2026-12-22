"""双引擎（Google Antigravity / ChatGPT 账号）的离线回归：临时 SQLite + 假 provider。

覆盖：google <-> chatgpt 降级顺序与半开重试；utility_engine=auto 优先 chatgpt 兜底 google；
思考档位从接口读、读不到时标 default；保存只接受读到的档位；Google 账号路由与 SIWC 路由。
不触碰真实登录态，不联网。
"""
import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import db  # noqa: E402
from app.providers import registry  # noqa: E402
from app.services import model_catalog, model_reasoning, workspace_agent_siwc_auth as auth  # noqa: E402


class Fake:
    def __init__(self, healthy=True, google=False, configured=True):
        self.healthy, self.forgot = healthy, []
        self._configured = configured
        if google:
            async def forget_session(key):
                self.forgot.append(key)
            self.forget_session = forget_session

    def forget_session(self, key):
        self.forgot.append(key)

    def configured(self):
        return self._configured

    async def health(self):
        return self.healthy


class TempDB(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "engines.db"
        conn = sqlite3.connect(self.path)
        conn.executescript((ROOT / "backend/db/schema.sql").read_text(encoding="utf-8"))
        conn.execute("INSERT INTO personas (id, name, language, profile_json) VALUES (5, 'Tester', 'ja', '{}')")
        conn.execute("INSERT INTO sessions (id, persona_id, language) VALUES (19, 5, 'ja')")
        conn.execute("INSERT INTO session_pointers (session_id, persona_id, engine, pointer) VALUES (19, 5, 'google', 'cli-old')")
        conn.commit()
        conn.close()
        p = patch.object(db, "DB_PATH", self.path)
        p.start()
        self.addCleanup(p.stop)
        self.reset()
        self.addCleanup(self.reset)
        model_reasoning._observed.clear()

    def reset(self):
        registry._session_engine.clear()
        registry._session_intended.clear()
        registry._pinned_at.clear()
        registry._primary = registry._chatgpt = None

    def setting(self, key, value):
        conn = sqlite3.connect(self.path)
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
        conn.commit()
        conn.close()

    def value(self, sql):
        conn = sqlite3.connect(self.path)
        try:
            row = conn.execute(sql).fetchone()
            return row[0] if row else None
        finally:
            conn.close()


class DualEngineFallbackTests(TempDB):
    def test_chatgpt_falls_back_to_google_and_half_open_recovers(self):
        gpt, google = Fake(), Fake(google=True)
        registry._chatgpt, registry._primary = gpt, google
        self.setting("chat_engine", "chatgpt")
        key = "p5s19"
        self.assertIs(registry.get_provider(key, is_new_session=False), gpt)
        self.assertIs(asyncio.run(registry.report_failure(key, RuntimeError("429"))), google)
        self.assertIn(key, gpt.forgot)
        self.assertEqual(self.value("SELECT value FROM settings WHERE key='degraded'"), "1")
        registry._pinned_at[key] -= registry._RETRY_INTENDED_AFTER_SEC + 1
        self.assertIs(asyncio.run(self._provider_in_loop(key)), gpt)
        self.assertIsNone(self.value("SELECT pointer FROM session_pointers WHERE session_id = 19 AND persona_id = 5 AND engine = 'google'"))
        registry.report_recovery(key)
        self.assertEqual(self.value("SELECT value FROM settings WHERE key='degraded'"), "0")
        google.healthy = False
        self.assertIsNone(asyncio.run(registry.report_failure(key, RuntimeError("down"))))

    def test_google_falls_back_to_chatgpt(self):
        gpt, google = Fake(), Fake(google=True)
        registry._chatgpt, registry._primary = gpt, google
        self.setting("chat_engine", "google")
        key = "p5s19"
        self.assertIs(registry.get_provider(key, is_new_session=False), google)
        self.assertIs(asyncio.run(registry.report_failure(key, RuntimeError("rate_limit"))), gpt)
        self.assertIn(key, google.forgot)
        self.assertIsNone(self.value("SELECT pointer FROM session_pointers WHERE session_id = 19 AND persona_id = 5 AND engine = 'google'"))

    async def _provider_in_loop(self, key):
        return registry.get_provider(key, is_new_session=False)

    def test_legacy_engines_normalize_to_google_and_utility_prefers_chatgpt(self):
        self.setting("chat_engine", "claude")
        self.setting("utility_engine", "deepseek")
        self.setting("listening_subscription", "custom")
        registry.normalize_settings()
        self.assertEqual(registry.feature_engine("chat"), "google")
        self.assertEqual(registry.feature_engine("listening"), "google")
        registry._chatgpt = Fake(configured=True)
        self.assertEqual(registry.feature_engine("utility"), "chatgpt")
        registry._chatgpt = Fake(configured=False)
        self.assertEqual(registry.feature_engine("utility"), "google")


class ReasoningTests(TempDB):
    def test_levels_come_from_the_api_or_are_marked_default(self):
        api = model_reasoning.decorate("google", [
            {"id": "thinker", "label": "Thinker", "reasoning": model_reasoning.options({"supported_reasoning_levels": ["minimal", "high"]})},
            {"id": "plain", "label": "Plain"},
        ])
        self.assertEqual(api[0]["reasoning"]["source"], "api")
        self.assertEqual([x["id"] for x in api[0]["reasoning"]["levels"]], ["minimal", "high"])
        self.assertEqual(api[1]["reasoning"]["source"], "default")
        self.assertEqual([x["id"] for x in api[1]["reasoning"]["levels"]], list(model_reasoning.DEFAULT_LEVELS))

    def test_google_choice_writes_the_chat_settings(self):
        reasoning = model_reasoning.options({"supported_reasoning_levels": ["low", "high"]})
        model_reasoning.save("google", "gemini-4-neon", "high", reasoning)
        self.assertEqual(self.value("SELECT value FROM settings WHERE key='chat_model_google'"), "gemini-4-neon")
        self.assertEqual(self.value("SELECT value FROM settings WHERE key='chat_reasoning_google'"), "high")
        self.assertEqual(model_reasoning.get_effort("google", "gemini-4-neon"), "high")

    def test_models_endpoint_and_reasoning_endpoint(self):
        from fastapi.testclient import TestClient
        from app import main
        rows = [{"id": "gemini-4-neon", "label": "Gemini 4 Neon",
                 "reasoning": {"levels": [{"id": "high", "label": "high"}], "default": "high"}},
                {"id": "gemini-pro-orchestrator", "label": "Orchestrator"}]
        client = TestClient(main.app, base_url="http://127.0.0.1:8787")
        with patch.object(model_catalog, "discover", AsyncMock(side_effect=lambda engine, transport=None: [dict(r) for r in rows])):
            body = client.get("/api/engines/google/models").json()["models"]
            self.assertEqual([m["reasoning"]["source"] for m in body], ["api", "default"])
            self.assertEqual(client.post("/api/engines/google/reasoning", json={"model": "gemini-4-neon", "effort": "low"}).status_code, 422)
            ok = client.post("/api/engines/google/reasoning", json={"model": "gemini-4-neon", "effort": "high"})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json()["reasoning"]["selected"], "high")
            self.assertEqual(model_reasoning.get_effort("google", "gemini-4-neon"), "high")
            self.assertEqual(client.get("/api/engines/claude/models").status_code, 404)
            self.assertEqual(client.get("/api/engines/codex/models").status_code, 404)

    def test_chatgpt_models_come_from_the_account_catalog(self):
        listing = [{"slug": "gpt-a", "display_name": "GPT A", "reasoning": {"levels": [{"id": "low", "label": "low"}], "default": None}},
                   {"slug": "gpt-b", "display_name": "GPT B"}]
        runtime = SimpleNamespace(get_access_token=AsyncMock(return_value="t"), select_model=lambda *a, **k: None,
                                  metadata=lambda: {"selected_model": None})
        with patch("app.services.workspace_agent_siwc.list_models", AsyncMock(return_value=listing)), \
                patch.object(auth, "runtime", return_value=runtime):
            rows = asyncio.run(model_catalog.chatgpt_models())
            self.assertEqual([(r["id"], r["reasoning"]["source"]) for r in rows], [("gpt-a", "api"), ("gpt-b", "default")])
            with self.assertRaises(ValueError):
                asyncio.run(model_reasoning.save_chatgpt("not-listed", None))
            self.assertEqual(asyncio.run(model_reasoning.save_chatgpt("gpt-a", "low"))["reasoning"]["selected"], "low")


class GoogleRouteTests(TempDB):
    def test_google_auth_and_usage_routes(self):
        from fastapi.testclient import TestClient
        from app import main
        fake = AsyncMock()
        fake.probe_auth = AsyncMock(return_value={"installed": True, "available": True, "authorized": True, "authorization_state": "authorized", "model": "gemini-4-neon", "reasoning": "medium"})
        fake.start_login = AsyncMock(return_value={"installed": True, "available": True, "authorized": False, "authorization_state": "pending", "expires_in": 300})
        fake.cancel_login = AsyncMock(return_value={"installed": True, "available": False, "authorized": False, "authorization_state": "unauthenticated"})
        fake.usage = AsyncMock(return_value={"available": True, "five_hour_pct": 4.0, "seven_day_pct": 28.0})
        with patch.object(registry, "_get_primary", return_value=fake):
            c = TestClient(main.app, base_url="http://127.0.0.1:8787")
            self.assertEqual(c.get("/api/engines/google/status?probe=1").json()["authorization_state"], "authorized")
            self.assertEqual(c.post("/api/engines/google/login").json()["authorization_state"], "pending")
            self.assertEqual(c.post("/api/engines/google/cancel").json()["authorization_state"], "unauthenticated")
            self.assertEqual(c.get("/api/usage").json()["five_hour_pct"], 4.0)

    def test_normalize_settings_and_plan_provider_validation(self):
        from pydantic import ValidationError
        from app.routers.workspace_agent import Plan

        self.setting("engine", "claude")
        self.setting("chat_engine", "deepseek")
        self.assertEqual(registry.engines_status()["current_engine"], "google")
        registry.normalize_settings()
        self.assertEqual(self.value("SELECT value FROM settings WHERE key='engine'"), "google")
        self.assertEqual(self.value("SELECT value FROM settings WHERE key='chat_engine'"), "google")

        self.assertEqual(Plan(provider="google", message="hi").provider, "google")
        with self.assertRaises(ValidationError):
            Plan(provider="claude", message="hi")


class SiwcRouteTests(TempDB):
    def client(self, client=("127.0.0.1", 50000)):
        from fastapi.testclient import TestClient
        from app import main
        return TestClient(main.app, base_url="http://127.0.0.1:8787", client=client)

    def test_status_requires_local_same_origin(self):
        fake = SimpleNamespace(enabled=True, metadata=lambda: {"configured": True, "authorization_state": "authorized",
                                                               "selected_model": "gpt-a", "account_label": "someone@example.com"})
        with patch.object(auth, "runtime", return_value=fake):
            c = self.client()
            self.assertEqual(c.get("/api/workspace-agent/siwc/status").status_code, 200)
            self.assertEqual(c.get("/api/workspace-agent/siwc/status", headers={"Origin": "https://evil.example"}).status_code, 403)
            self.assertEqual(c.get("/api/workspace-agent/siwc/status", headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)
            remote = self.client(client=("192.168.1.20", 50000))
            self.assertEqual(remote.get("/api/workspace-agent/siwc/status").status_code, 403)
            self.assertEqual(c.post("/api/workspace-agent/siwc/login", json={"approved": True}).status_code, 403)

    def test_login_link_is_served_by_the_runtime_not_fastapi(self):
        from app.services import workspace_agent_siwc_live as live

        class Protector:
            def CryptProtectData(self, plain, *args):
                return b"x" + plain

            def CryptUnprotectData(self, raw, *args):
                return None, raw[1:]

        with tempfile.TemporaryDirectory() as folder:
            store = live.DPAPIStore(enabled=True, root=folder, protector=Protector())
            runtime = live.SIWCRuntime(enabled=True, store=store, client=live.OfficialClient(enabled=False))
            try:
                started = runtime.start(approved=True)
                url = started["browser_url"]
                self.assertTrue(url.startswith("http://127.0.0.1:") and "/begin?ticket=" in url)
                self.assertNotIn(":8787", url)
                response = httpx.get(url, follow_redirects=False, trust_env=False, timeout=5)
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.headers["location"].startswith(auth.AUTHORIZE_ENDPOINT))
                self.assertTrue(json.loads((Path(folder) / "session.dpapi").read_bytes()[1:])["host_id"].startswith("urn:uuid:"))
            finally:
                runtime.cancel()


if __name__ == "__main__":
    unittest.main()
