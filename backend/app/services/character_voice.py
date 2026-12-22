"""Saved read-aloud voices and their shared synthesis configurations."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import unicodedata

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..db import get_conn
from . import listening_tts

KEY = "character_voice"


class VoiceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class JapaneseParams(VoiceSettings):
    speedScale: float = Field(ge=0.5, le=2)
    pitchScale: float = Field(ge=-0.15, le=0.15)
    intonationScale: float = Field(ge=0, le=2)
    volumeScale: float = Field(ge=0, le=2)
    pauseLengthScale: float = Field(ge=0, le=2)
    prePhonemeLength: float = Field(ge=0, le=1)
    postPhonemeLength: float = Field(ge=0, le=1)
    # Same-speaker breath layer. Old saved voices remain dry.
    whisper: float = Field(default=0, ge=0, le=0.5)


class JapaneseVoice(VoiceSettings):
    style: int = Field(ge=0, le=2147483647)
    speaker: str = Field(min_length=1, max_length=100)
    style_name: str = Field(min_length=1, max_length=100)
    params: JapaneseParams


class EnglishVoice(VoiceSettings):
    base: str
    rate: float = Field(ge=0.6, le=1.8)
    pitch: float = Field(ge=-12, le=12)
    breath: float = Field(ge=-40, le=0)
    nasal: float = Field(ge=0, le=6)
    close: float = Field(ge=0, le=4)
    heart_mix: float = Field(default=0, ge=0, le=1)

    @field_validator("base")
    @classmethod
    def validate_base(cls, value):
        if not listening_tts.valid_kokoro_voice("en", value):
            raise ValueError("Invalid Kokoro English voice")
        return value


class CharacterVoice(VoiceSettings):
    ja: JapaneseVoice
    en: EnglishVoice


ORIGINAL = CharacterVoice(
    ja=JapaneseVoice(
        style=49, speaker="ナースロボ＿タイプＴ", style_name="恐怖",
        params=JapaneseParams(speedScale=1.10, pitchScale=0.04, intonationScale=1.45, volumeScale=1.0,
                              pauseLengthScale=1.0, prePhonemeLength=0.1, postPhonemeLength=0.1),
    ),
    en=EnglishVoice(base="af_nicole", rate=1.34, pitch=5.5, breath=-28, nasal=2, close=1.5),
)


def _nurse(style, speed, pitch, intonation, pause, whisper, volume=1.0):
    return JapaneseVoice(
        style=style, speaker="ナースロボ＿タイプＴ", style_name={47: "ノーマル", 48: "楽々"}[style],
        params=JapaneseParams(speedScale=speed, pitchScale=pitch, intonationScale=intonation,
                              volumeScale=volume, pauseLengthScale=pause, prePhonemeLength=.06,
                              postPhonemeLength=.14, whisper=whisper),
    )


PRESETS = {
    "private": CharacterVoice(
        ja=_nurse(48, 1.00, -.06, 1.05, .79, .34),
        en=EnglishVoice(base="af_nicole", heart_mix=.40, rate=1.21, pitch=3.4, breath=-37, nasal=.9, close=2.5),
    ),
    "sleepy": CharacterVoice(
        ja=_nurse(47, .97, -.04, .91, .92, .31, 1.25),
        en=EnglishVoice(base="af_nicole", heart_mix=.24, rate=1.12, pitch=2.7, breath=-36, nasal=.6, close=3),
    ),
    "sweet": CharacterVoice(
        ja=_nurse(48, 1.06, -.01, 1.13, .70, .15),
        en=EnglishVoice(base="af_nicole", heart_mix=.58, rate=1.20, pitch=3.9, breath=-38, nasal=1.3, close=2),
    ),
}
DEFAULTS = PRESETS["private"]
SAMPLES = {"ja": "ねえ、もう寝ちゃうの？　あとちょっとだけ、そばにいて。",
           "en": "Hey, are you going to sleep already? Stay with me a little longer."}


def spoken_text(text: str, language: str | None) -> str:
    """Clean chat and auditions identically, including one-character replies."""
    kept = "".join(c for c in text if unicodedata.category(c) not in ("So", "Cs", "Co", "Sk")
                   and not 0xFE00 <= ord(c) <= 0xFE0F and c != "\u200d")
    text = " ".join(kept.split())
    if not any(c.isalnum() for c in text):
        return ""
    if len(text) == 1:
        text += "。" if language == "ja" else "."
    return text


def sample_path(language: str, voice: JapaneseVoice | EnglishVoice) -> Path:
    """A changed preset or line must never play an old recording."""
    key = sha256((SAMPLES[language] + voice.model_dump_json()).encode()).hexdigest()[:16]
    return Path(__file__).with_name("voice_samples") / f"{language}-{key}.wav"


def _read(conn) -> CharacterVoice:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (KEY,)).fetchone()
    if row:
        try:
            return CharacterVoice.model_validate_json(row[0])
        except ValueError:
            pass
    return DEFAULTS


def load() -> CharacterVoice:
    with closing(get_conn()) as conn:
        return _read(conn)


def save(voice: CharacterVoice | JapaneseVoice | EnglishVoice) -> None:
    with closing(get_conn()) as conn, conn:
        if not isinstance(voice, CharacterVoice):
            # Only replace the selected language, including when two windows are open.
            conn.execute("BEGIN IMMEDIATE")
            lang = "ja" if isinstance(voice, JapaneseVoice) else "en"
            voice = _read(conn).model_copy(update={lang: voice})
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                     (KEY, voice.model_dump_json()))


def japanese_config(voice: JapaneseVoice) -> listening_tts.VoicevoxConfig:
    return listening_tts.VoicevoxConfig({"A": voice.style}, voice.params.model_dump())


def english_config(voice: EnglishVoice) -> listening_tts.KokoroConfig | None:
    config = listening_tts.configured("en", {"A": voice.base})
    if config and voice.base == "af_nicole" and voice.heart_mix:
        if not (config.assets / "voices" / "af_heart.pt").is_file():
            return None
        return replace(config, heart_mix=voice.heart_mix)
    return config
