"""Same-origin endpoints for today's guided learning session."""
from contextlib import closing

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict

from ..db import get_conn
from ..security import same_origin
from ..services.languages import LanguageTag
from ..services.learning import daily

router = APIRouter(prefix='/daily', tags=['daily'], dependencies=[Depends(same_origin)])


class SessionBody(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')

    language: LanguageTag


class SkipBody(SessionBody):
    step_id: str


@router.get('/session')
def session(language: LanguageTag):
    with closing(get_conn()) as conn:
        return daily.get_or_create(conn, language)


@router.post('/session/refresh')
def refresh(body: SessionBody):
    with closing(get_conn()) as conn:
        return daily.get_or_create(conn, body.language, force_refresh=True)


@router.post('/session/skip')
def skip(body: SkipBody):
    with closing(get_conn()) as conn:
        try:
            return daily.skip_step(conn, body.language, body.step_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.post('/pick-reading')
def pick_reading(body: SessionBody):
    with closing(get_conn()) as conn:
        try:
            return daily.pick_reading(conn, body.language)
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
