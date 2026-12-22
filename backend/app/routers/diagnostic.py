"""Teacher settings and placement diagnostic endpoints."""
from contextlib import closing

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, ValidationError

from ..db import get_conn
from ..security import same_origin
from ..services.languages import LanguageTag
from ..services.learning import diagnostic, profile
from . import fluency

router = APIRouter(tags=['teacher'], dependencies=[Depends(same_origin)])
# The app mounts teacher routes under /api through this router.
router.include_router(fluency.router)


class StrictBody(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class ProfileUpdate(StrictBody):
    language: LanguageTag
    goal_exam: profile.GoalExam | None = None
    target_score: profile.TargetScore | None = None
    daily_minutes: profile.DailyMinutes | None = None
    self_level: profile.SelfLevel | None = None
    skip_overviews: bool | None = None
    blend_everyday: bool | None = None
    sync_course: bool = True
    sync_listening: bool = False


class SupervisionUpdate(StrictBody):
    mode: profile.SupervisionMode | None = None
    start_on_today: bool | None = None


class DiagnosticStart(StrictBody):
    language: LanguageTag
    course_id: str | None = None
    include_audio: bool = False


class DiagnosticSubmit(StrictBody):
    run_id: int
    answers: diagnostic.DiagnosticAnswers | list


@router.get('/teacher/profile')
def get_profile(language: LanguageTag):
    with closing(get_conn()) as conn:
        return profile.get_profile(conn, language)


@router.put('/teacher/profile')
def put_profile(body: ProfileUpdate):
    data = body.model_dump(exclude_unset=True, exclude={'language', 'sync_course', 'sync_listening'})
    if data.get('blend_everyday') is None:
        data.pop('blend_everyday', None)
    with closing(get_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            return profile.save_profile(conn, body.language, data, sync_course=body.sync_course,
                                        sync_listening=body.sync_listening)
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_context=False)
            raise HTTPException(422, [{**error, 'loc': ('body', *error['loc'])} for error in errors]) from exc


@router.get('/teacher/supervision')
def get_supervision():
    with closing(get_conn()) as conn:
        return profile.get_supervision(conn)


@router.put('/teacher/supervision')
def put_supervision(body: SupervisionUpdate):
    with closing(get_conn()) as conn, conn:
        return profile.save_supervision(conn, body.mode, body.start_on_today)


@router.get('/diagnostic/latest')
def get_latest(language: LanguageTag):
    with closing(get_conn()) as conn:
        return {'latest': diagnostic.latest(conn, language)}


@router.post('/diagnostic/start', status_code=201)
def start(body: DiagnosticStart):
    with closing(get_conn()) as conn, conn:
        try:
            return diagnostic.start(conn, body.language, body.course_id, body.include_audio)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.post('/diagnostic/submit')
def submit(body: DiagnosticSubmit):
    with closing(get_conn()) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        return diagnostic.submit(conn, body.run_id, body.answers)


@router.get('/diagnostic/{run_id}/audio/{item_index}')
def audio(run_id: int, item_index: int):
    with closing(get_conn()) as conn:
        return Response(diagnostic.audio(conn, run_id, item_index), media_type='audio/wav')
