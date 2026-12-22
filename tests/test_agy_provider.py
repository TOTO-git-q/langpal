"""Google (Antigravity agy acp) provider 离线回归测试：假 ACP stdio 子进程，不触碰真实登录。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import db  # noqa: E402
from app.providers import agy  # noqa: E402


class FakeAcpClient(agy._AcpClient):
    def __init__(self, *, require_auth: bool = False, stream_chunks: tuple[str, ...] = ("你好", "世界")) -> None:
        super().__init__(exe_path="fake-agy.exe")
        self.require_auth = require_auth
        self.stream_chunks = stream_chunks
        self.calls: list[tuple[str, dict]] = []
        self.running = True
        self.closed_sids: list[str] = []

    def is_running(self) -> bool:
        return self.running

    async def ensure_connected(self) -> None:
        self.running = True

    async def close(self) -> None:
        self.running = False

    async def request(self, method: str, params: dict | None = None, *, timeout: float = 120.0, ensure_ready: bool = True):
        params = dict(params or {})
        self.calls.append((method, params))
        if method == "session/new":
            if self.require_auth:
                raise agy.AgyAuthRequired()
            return {
                "sessionId": "sid-1",
                "models": {
                    "currentModelId": "gemini-4-neon-high",
                    "availableModels": [
                        {"modelId": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
                        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                        {"modelId": "gemini-4-hydrogen-low", "name": "Gemini 4 Hydrogen (Low)"},
                    ],
                },
                "configOptions": [{"id": "thought_level", "currentValue": "high"}],
            }
        if method == "session/resume":
            if params.get("sessionId") == "bad-sid":
                raise agy.AgyError("rpc_-32002", "not found")
            return {"sessionId": params["sessionId"]}
        if method == "session/set_model":
            return {}
        if method == "session/close":
            self.closed_sids.append(params.get("sessionId", ""))
            return {}
        if method == "authenticate":
            self.require_auth = False
            return {}
        if method == "auth/logout":
            self.require_auth = True
            return {}
        if method == "session/prompt":
            sid = params["sessionId"]
            q = self._session_queues.get(sid)
            if q is not None:
                for chunk in self.stream_chunks:
                    q.put_nowait({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}})
            return {"stopReason": "end_turn"}
        return {}


class AgyProviderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "agy.db"
        conn = sqlite3.connect(self.path)
        try:
            conn.executescript((ROOT / "backend/db/schema.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO personas (id, name, language, profile_json) VALUES (5, 'AmeTest', 'ja', '{}')")
            conn.execute("INSERT INTO sessions (id, persona_id, language) VALUES (10, 5, 'ja')")
            conn.commit()
        finally:
            conn.close()
        self.patches = [
            patch.object(db, "DB_PATH", self.path),
            patch.object(db, "DATA_DIR", Path(self.temp.name)),
            patch.object(agy, "DATA_DIR", Path(self.temp.name)),
            patch.object(agy, "resolve_agy_exe", return_value="fake-agy.exe"),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        agy._auth_state.update(state="unknown", error=None, checked_at=0.0)
        agy._variant_map.clear()
        agy._raw_models_cache.clear()

    def test_model_aggregation_and_usage_parsing(self):
        models, vmap, default_base = agy._aggregate_models(
            [
                {"modelId": "gemini-4-neon-low", "name": "Gemini 4 Neon (Low)"},
                {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
                {"modelId": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"},
            ],
            config_options=[{"id": "thought_level", "currentValue": "high"}],
            current_model_id="gemini-4-neon-high",
        )
        self.assertEqual(default_base, "gemini-4-neon")
        self.assertEqual(models[0]["id"], "gemini-4-neon")
        self.assertEqual(models[0]["reasoning"]["default"], "high")
        self.assertEqual([x["id"] for x in models[0]["reasoning"]["levels"]], ["low", "high"])
        self.assertEqual(vmap[("gemini-4-neon", "low")], "gemini-4-neon-low")
        self.assertNotIn("reasoning", models[1])

        u = agy._parse_usage_output(
            "Gemini Models\tWeekly Limit Remaining\t72%\t2026-12-12T22:00:34Z\n"
            "Gemini Models\tFive Hour Limit Remaining\t96%\t2026-12-06T18:00:34Z\n"
        )
        self.assertTrue(u["available"])
        self.assertEqual(u["five_hour_pct"], 4.0)
        self.assertEqual(u["seven_day_pct"], 28.0)

    def test_stream_chat_vision_and_pointer_resume_fallback(self):
        img = Path(self.temp.name) / "pic.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("INSERT INTO session_pointers (session_id, persona_id, engine, pointer) VALUES (10, 5, 'google', 'bad-sid')")
            conn.commit()
        finally:
            conn.close()

        client = FakeAcpClient()
        provider = agy.AgyProvider(client=client)

        async def collect():
            out = []
            async for part in provider.stream_chat("p5s10", "SYSTEM", "hello", image_paths=[str(img)]):
                out.append(part)
            return "".join(out)

        text = asyncio.run(collect())
        self.assertEqual(text, "你好世界")
        methods = [m for m, _ in client.calls]
        self.assertEqual(methods[:3], ["session/resume", "session/new", "session/set_model"])
        prompt_call = next(p for m, p in client.calls if m == "session/prompt")
        self.assertEqual(prompt_call["prompt"][0]["type"], "image")
        self.assertEqual(prompt_call["prompt"][0]["mimeType"], "image/png")

    def test_generate_json_and_permission_cancel(self):
        client = FakeAcpClient(stream_chunks=('```json\n{"ok": true, "word": "apple"}\n```',))
        provider = agy.AgyProvider(client=client)
        res = asyncio.run(provider.generate_json(
            "test",
            {"type": "object", "properties": {"ok": {"type": "boolean"}, "word": {"type": "string"}}, "required": ["ok", "word"]},
        ))
        self.assertEqual(res, {"ok": True, "word": "apple"})
        self.assertIn("sid-1", client.closed_sids)

        # 验证服务端权限弹窗请求会被立刻拒绝
        sent = []
        raw_client = agy._AcpClient(exe_path="fake")

        async def fake_write(payload):
            sent.append(payload)

        with patch.object(raw_client, "_write", side_effect=fake_write):
            asyncio.run(raw_client._handle_server_request({"jsonrpc": "2.0", "id": 99, "method": "session/request_permission", "params": {}}))
        self.assertEqual(sent[0], {"jsonrpc": "2.0", "id": 99, "result": {"outcome": {"outcome": "cancelled"}}})

    def test_auth_probe_login_and_logout(self):
        client = FakeAcpClient(require_auth=True)
        provider = agy.AgyProvider(client=client)

        st1 = asyncio.run(provider.probe_auth())
        self.assertEqual(st1["authorization_state"], "unauthenticated")
        self.assertFalse(asyncio.run(provider.health()))

        async def run_login():
            await provider.start_login()
            if agy._login_task:
                await agy._login_task

        asyncio.run(run_login())
        self.assertEqual(agy.auth_status()["authorization_state"], "authorized")
        self.assertTrue(asyncio.run(provider.health()))

        st2 = asyncio.run(provider.logout())
        self.assertEqual(st2["authorization_state"], "unauthenticated")

    def test_orchestrator_model_id_and_vision_setting(self):
        self.assertEqual(agy._resolve_model_id("gemini-pro-orchestrator-neon", "low"), "gemini-pro-orchestrator-neon")
        provider = agy.AgyProvider(client=FakeAcpClient())
        self.assertTrue(provider.supports_vision())
        conn = sqlite3.connect(self.path)
        try:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('vision_engine', 'none')")
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(provider.supports_vision())


if __name__ == "__main__":
    unittest.main()
