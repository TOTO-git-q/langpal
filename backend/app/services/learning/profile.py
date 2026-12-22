"""Per-language learner profiles and global teacher preferences."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from .. import course, languages, listening_preferences

GoalExam = Annotated[str, Field(max_length=48)]
TargetScore = Annotated[str, Field(max_length=40)]
DailyMinutes = Annotated[int, Field(ge=5, le=120)]
SelfLevel = Literal['beginner', 'intermediate', 'upper', 'advanced']
SupervisionMode = Literal['off', 'gentle', 'ame']

DEFAULT_EXAMS = {'en': 'toefl-2026', 'ja': 'n1'}
_PROFILE_PREFIX = 'learner_profile:'
_MODE_KEY = 'teacher_supervision_mode'
_START_KEY = 'teacher_start_on_today'
_MODES = ('off', 'gentle', 'ame')


class LearnerProfile(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')

    goal_exam: GoalExam
    target_score: TargetScore = ''
    daily_minutes: DailyMinutes = 20
    self_level: SelfLevel = 'intermediate'
    skip_overviews: bool = True
    blend_everyday: bool = True
    diagnostic_completed_at: str | None = None
    weak_skills: list[str] = Field(default_factory=list, max_length=20)
    skipped_units: list[str] = Field(default_factory=list, max_length=200)
    recommended_difficulty: Literal['foundation', 'intermediate', 'challenge'] = 'intermediate'


def _value(conn, key: str) -> str | None:
    row = conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
    return row[0] if row else None


def _save(conn, key: str, value: str) -> None:
    conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)', (key, value))


def get_profile(conn, language: str) -> dict:
    raw = _value(conn, _PROFILE_PREFIX + language)
    saved = None
    if raw is not None:
        try:
            saved = LearnerProfile.model_validate_json(raw)
        except ValueError:
            pass
    if saved is None:
        preset = course.language_settings(conn, language).preset
        saved = LearnerProfile(goal_exam=preset or DEFAULT_EXAMS.get(language, 'general'))
    return {**saved.model_dump(), 'language': language, 'configured': raw is not None}


def save_profile(conn, language: str, data: dict, *, sync_course: bool = True,
                 sync_listening: bool = False) -> dict:
    current = get_profile(conn, language)
    del current['language'], current['configured']
    saved = LearnerProfile.model_validate({**current, **data})
    _save(conn, _PROFILE_PREFIX + language, saved.model_dump_json())

    if sync_course:
        outline = course.presets().get(saved.goal_exam)
        if outline and outline.language == language and language in languages.registered(conn):
            course.save_language_settings(conn, language, course.Teaching(mode='ambient', preset=saved.goal_exam))
    if sync_listening:
        key = listening_preferences.PREFIX + language
        raw = _value(conn, key)
        try:
            plan = listening_preferences.Plan.model_validate_json(raw) if raw is not None else listening_preferences.Plan()
        except ValueError:
            plan = listening_preferences.Plan()
        plan.difficulty = saved.recommended_difficulty
        _save(conn, key, plan.model_dump_json())
    return {**saved.model_dump(), 'language': language, 'configured': True}


def get_supervision(conn) -> dict:
    mode = _value(conn, _MODE_KEY)
    return {'mode': mode if mode in _MODES else 'ame', 'start_on_today': _value(conn, _START_KEY) == '1'}


def save_supervision(conn, mode: str | None = None, start_on_today: bool | None = None) -> dict:
    if mode is not None and mode not in _MODES:
        raise ValueError('无效的教师监督模式')
    if start_on_today is not None and type(start_on_today) is not bool:
        raise ValueError('启动时打开今日页面的设置必须为布尔值')
    if mode is not None:
        _save(conn, _MODE_KEY, mode)
    if start_on_today is not None:
        _save(conn, _START_KEY, '1' if start_on_today else '0')
    return get_supervision(conn)
