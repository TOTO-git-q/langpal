"""Same-origin routes for solo fluency practice."""
from contextlib import closing

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from ..db import get_conn
from ..security import same_origin
from ..services.languages import LanguageTag
from ..services.learning import fluency

router = APIRouter(prefix='/fluency', tags=['fluency'], dependencies=[Depends(same_origin)])


class Body(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class Start(Body):
    language: LanguageTag


class Timed(Body):
    active_seconds: int = Field(ge=0)


class SpeedRead(Timed):
    passage_id: str
    answers: list[int]
    repeated: bool = False


class NarrowListen(Timed):
    clip_id: str
    answers: list[int]
    replays: int = Field(0, ge=0)
    used_captions: bool = False


class Freewrite(Timed):
    prompt_id: str
    text: str


class Round(Timed):
    limit_seconds: int
    transcript: str | None = None
    words_or_chars: int | None = Field(None, ge=0)
    facts_covered: int = Field(ge=0, le=3)


class Speak432(Body):
    prompt_id: str
    rounds: list[Round] = Field(min_length=3, max_length=3)


def _run(operation, *, write=False, **data):
    with closing(get_conn()) as conn, conn:
        if write:
            conn.execute('BEGIN IMMEDIATE')
        try:
            return operation(conn, **data)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.get('/overview')
def overview(language: LanguageTag):
    return _run(fluency.overview, language=language)


@router.post('/speed-read/start')
def start_speed_read(body: Start):
    return _run(fluency.start_speed_read, language=body.language)


@router.post('/speed-read/submit')
def submit_speed_read(body: SpeedRead):
    return _run(fluency.submit_speed_read, write=True, **body.model_dump())


@router.post('/narrow-listen/start')
def start_narrow_listen(body: Start):
    return _run(fluency.start_narrow_listen, language=body.language)


@router.get('/narrow-listen/{clip_id}/audio')
def narrow_listen_audio(clip_id: str):
    try:
        with closing(get_conn()) as conn:
            recording = fluency.narrow_listen_audio(conn, clip_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, 'Listening audio is temporarily unavailable') from exc
    return Response(recording, media_type='audio/wav')


@router.post('/narrow-listen/submit')
def submit_narrow_listen(body: NarrowListen):
    return _run(fluency.submit_narrow_listen, write=True, **body.model_dump())


@router.post('/freewrite/start')
def start_freewrite(body: Start):
    return _run(fluency.start_freewrite, language=body.language)


@router.post('/freewrite/submit')
def submit_freewrite(body: Freewrite):
    return _run(fluency.submit_freewrite, write=True, **body.model_dump())


@router.post('/speak-432/start')
def start_432(body: Start):
    return _run(fluency.start_432, language=body.language)


@router.post('/speak-432/submit')
def submit_432(body: Speak432):
    return _run(fluency.submit_432, write=True, **body.model_dump())
