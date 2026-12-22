"""Course concierge Google (Antigravity) adapter offline regression tests."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.providers import agy, registry  # noqa: E402
from app.services import workspace_agent_google as google_agent  # noqa: E402


class DummyArgs(BaseModel):
    value: int


class WorkspaceAgentGoogleTests(unittest.TestCase):
    def test_capabilities_reflect_auth_state(self):
        with patch.object(google_agent, "resolve_agy_exe", return_value=None):
            self.assertFalse(google_agent.capabilities()["configured"])
        with patch.object(google_agent, "resolve_agy_exe", return_value="fake-agy.exe"), \
             patch.object(agy, "auth_status", return_value={"authorization_state": "unauthenticated"}):
            self.assertFalse(google_agent.capabilities()["configured"])
        with patch.object(google_agent, "resolve_agy_exe", return_value="fake-agy.exe"), \
             patch.object(agy, "auth_status", return_value={"authorization_state": "authorized"}):
            cap = google_agent.capabilities()
            self.assertTrue(cap["configured"])
            self.assertTrue(cap["vision"])

    def test_generate_validates_proposal_and_blocks_invalid_output(self):
        tools = {"demo.set": ("Demo", DummyArgs)}
        fake_provider = AsyncMock()
        fake_provider.run_oneshot = AsyncMock(
            return_value='{"reply":"已生成方案","operations":[{"tool":"demo.set","args":{"value":1}}],"test_source_id":null}'
        )
        with patch.object(registry, "_get_primary", return_value=fake_provider):
            out = asyncio.run(google_agent.generate("改一下", {"inspect": {}}, tools))
        self.assertEqual(out["operations"][0]["args"]["value"], 1)

        fake_provider.run_oneshot = AsyncMock(return_value='{"reply":"bad","operations":[{"tool":"unknown","args":{}}],"test_source_id":null}')
        with patch.object(registry, "_get_primary", return_value=fake_provider):
            with self.assertRaises(google_agent.GoogleFailure) as err:
                asyncio.run(google_agent.generate("改一下", {}, tools))
        self.assertEqual(err.exception.code, "invalid_output")


if __name__ == "__main__":
    unittest.main()
