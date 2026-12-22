"""日语朗读走 VOICEVOX：她的声音默认就是作者调好的那一组；设置能存能读、越界的值不收；
引擎不在时日语退回 Kokoro；聊天里日语朗读用存下来的声音。"""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main  # noqa: E402
from app.routers import chat  # noqa: E402
from app.services import character_voice, listening_settings, listening_tts, voicevox  # noqa: E402

ORIGIN = {"Origin": "http://127.0.0.1:8765"}


class VoiceTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "voice.db"
        conn = sqlite3.connect(path)
        conn.executescript((ROOT / "backend/db/schema.sql").read_text(encoding="utf-8"))
        conn.commit()
        conn.close()
        patcher = mock.patch.object(db, "DB_PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_default_and_original_are_both_available(self):
        self.assertEqual(character_voice.load(), character_voice.PRESETS["private"])
        self.assertGreater(character_voice.load().ja.params.whisper, 0)
        self.assertGreater(character_voice.load().en.heart_mix, 0)
        self.assertEqual(len({v.ja.model_dump_json() for v in character_voice.PRESETS.values()}), 3)
        self.assertEqual(len({v.en.model_dump_json() for v in character_voice.PRESETS.values()}), 3)
        voice = character_voice.ORIGINAL
        self.assertEqual((voice.ja.style, voice.ja.speaker, voice.ja.style_name), (49, "ナースロボ＿タイプＴ", "恐怖"))
        p = voice.ja.params
        self.assertEqual((p.speedScale, p.pitchScale, p.intonationScale, p.pauseLengthScale), (1.10, 0.04, 1.45, 1.0))
        self.assertEqual((voice.en.base, voice.en.rate, voice.en.pitch), ("af_nicole", 1.34, 5.5))

    def test_saved_voice_comes_back(self):
        voice = character_voice.DEFAULTS.model_copy(deep=True)
        voice.ja.style, voice.ja.speaker, voice.ja.style_name = 91, "ぞん子", "低血圧"
        voice.ja.params.speedScale = 0.9
        character_voice.save(voice)
        again = character_voice.load()
        self.assertEqual((again.ja.style, again.ja.params.speedScale), (91, 0.9))

    def test_api_round_trip_and_rejects_out_of_range(self):
        client = TestClient(main.app, base_url="http://127.0.0.1:8765")
        body = client.get("/api/voice/character", headers=ORIGIN).json()
        self.assertEqual(body["saved"], body["presets"]["private"])
        self.assertEqual(body["original"]["ja"]["style"], 49)
        bad = body["saved"]
        bad["ja"]["params"]["speedScale"] = 3
        self.assertEqual(client.put("/api/voice/character", json=bad, headers=ORIGIN).status_code, 422)
        good = client.get("/api/voice/character", headers=ORIGIN).json()["saved"]
        good["en"]["rate"] = 1.1
        self.assertEqual(client.put("/api/voice/character", json=good, headers=ORIGIN).status_code, 200)
        self.assertEqual(character_voice.load().en.rate, 1.1)

    def test_old_saved_settings_are_not_upgraded_or_overwritten(self):
        old = character_voice.ORIGINAL.model_dump()
        del old["ja"]["params"]["whisper"], old["en"]["heart_mix"]
        old["ja"]["params"]["pitchScale"] = -.03
        with db.get_conn() as conn:
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?)", (character_voice.KEY, json.dumps(old)))
        before = character_voice.load()
        self.assertEqual(before.ja.params.pitchScale, -.03)
        self.assertEqual(before.ja.params.whisper, 0)
        self.assertEqual(before.en.heart_mix, 0)
        client = TestClient(main.app, base_url="http://127.0.0.1:8765")
        with mock.patch.object(character_voice, "english_config", return_value=object()):
            response = client.patch("/api/voice/character", json=character_voice.DEFAULTS.en.model_dump(), headers=ORIGIN)
            self.assertEqual(response.status_code, 200)
        self.assertEqual(character_voice.load().ja, before.ja)
        self.assertEqual(character_voice.load().en, character_voice.DEFAULTS.en)
        custom = character_voice.PRESETS["sleepy"].ja.model_dump()
        with mock.patch.object(voicevox, "available", return_value=True):
            response = client.patch("/api/voice/character", json=custom, headers=ORIGIN)
            self.assertEqual(response.status_code, 200)
        self.assertEqual(character_voice.load().en, character_voice.DEFAULTS.en)
        custom["params"]["whisper"] = 1.2
        self.assertEqual(client.patch("/api/voice/character", json=custom, headers=ORIGIN).status_code, 422)
        self.assertEqual(character_voice.load().ja, character_voice.PRESETS["sleepy"].ja)

    def test_preset_previews_are_read_only_and_custom_lines_do_not_reuse_the_sample(self):
        client = TestClient(main.app, base_url="http://127.0.0.1:8765")
        before = character_voice.load()
        for lang in ("ja", "en"):
            for profile in [*character_voice.PRESETS.values(), character_voice.ORIGINAL]:
                voice = getattr(profile, lang)
                body = {"language": lang, "text": character_voice.SAMPLES[lang], "voice": voice.model_dump()}
                with mock.patch("app.routers.voice_settings._character_preview", return_value=b"custom") as render:
                    response = client.post("/api/voice/preview", json=body, headers=ORIGIN)
                    self.assertEqual(response.status_code, 200)
                    listening_tts.validate_wav(response.content)
                    render.assert_not_called()
                    body["text"] = "Are you there?" if lang == "en" else "まだいる？"
                    self.assertEqual(client.post("/api/voice/preview", json=body, headers=ORIGIN).content, b"custom")
                    render.assert_called_once()
        self.assertEqual(before, character_voice.load())

    def test_legacy_session_and_single_character_message_keep_their_voice(self):
        with db.get_conn() as conn:
            conn.execute("INSERT INTO personas(id,name,language) VALUES(733,'糖糖','ja')")
            conn.execute("INSERT INTO sessions(id,persona_id,language) VALUES(1,733,'ja')")
            conn.execute("INSERT INTO messages(id,session_id,role,content) VALUES(1,1,'assistant','え')")
            conn.execute("INSERT INTO messages(id,session_id,role,content) VALUES(2,1,'user','test')")
        with mock.patch.object(voicevox, "available", return_value=True):
            lang, cfg, lines, _ = chat._speech_source(1)
            self.assertEqual((lang, cfg.styles["A"], lines[0].text), ("ja", character_voice.DEFAULTS.ja.style, "え。"))
            client = TestClient(main.app, base_url="http://127.0.0.1:8765")
            self.assertEqual(client.post("/api/chat/messages/2/speech", headers=ORIGIN).status_code, 404)

    def test_changing_only_the_mix_invalidates_chat_audio(self):
        voice = character_voice.DEFAULTS.model_copy(deep=True)
        key = lambda: chat._speech_cache_key(88, character_voice.japanese_config(voice.ja), None)
        old = key()
        voice.ja.params.whisper = .12
        self.assertNotEqual(old, key())

    def test_a_guest_does_not_inherit_ames_whisper(self):
        with mock.patch.object(voicevox, "available", return_value=True):
            config, _, _ = chat._speech_profile("ja", "Emma")
        self.assertNotIn("whisper", config.params)

    def test_japanese_listening_uses_voicevox_only_when_the_engine_is_there(self):
        settings, key = listening_settings.load()
        with mock.patch.object(voicevox, "available", return_value=True):
            self.assertIsInstance(listening_tts.configured_synthesis("ja", settings, key), listening_tts.VoicevoxConfig)
            self.assertNotIsInstance(listening_tts.configured_synthesis("en", settings, key), listening_tts.VoicevoxConfig)
        with mock.patch.object(voicevox, "available", return_value=False):
            self.assertNotIsInstance(listening_tts.configured_synthesis("ja", settings, key), listening_tts.VoicevoxConfig)

    def test_japanese_read_aloud_uses_the_saved_voice(self):
        voice = character_voice.DEFAULTS.model_copy(deep=True)
        voice.ja.style = 91
        character_voice.save(voice)
        with mock.patch.object(voicevox, "available", return_value=True):
            config, speaker, timbre = chat._speech_profile("ja", "糖糖（あめ）")
        self.assertIsInstance(config, listening_tts.VoicevoxConfig)
        self.assertEqual(config.styles[speaker], 91)
        self.assertIsNone(timbre)

    def test_no_engine_path_means_unavailable(self):
        with mock.patch.dict("os.environ", {"LANGPAL_VOICEVOX_ENGINE": ""}):
            self.assertFalse(voicevox.available())
        with mock.patch.dict("os.environ", {"LANGPAL_VOICEVOX_ENGINE": str(Path(self.temp.name) / "missing.exe")}):
            self.assertFalse(voicevox.available())


if __name__ == "__main__":
    unittest.main()
