"""Render only LangPal's built-in audition lines using the configured local engines."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app import main  # noqa: F401,E402  load local voice engine paths from .env
from app.routers import voice_settings as api  # noqa: E402
from app.services import character_voice as cv, listening_tts  # noqa: E402


def render():
    for language, preview in [("ja", api.JapanesePreview), ("en", api.EnglishPreview)]:
        for key, profile in {**cv.PRESETS, "original": cv.ORIGINAL}.items():
            voice = getattr(profile, language)
            body = preview(language=language, voice=voice, text=cv.SAMPLES[language])
            audio = api._character_preview(body)
            listening_tts.validate_wav(audio)
            path = cv.sample_path(language, voice)
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(audio)
            print(key, path.name, len(audio), flush=True)


if __name__ == "__main__":
    render()
