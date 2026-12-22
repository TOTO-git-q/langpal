"""Same-origin endpoints for task-based output practice."""
from contextlib import closing
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..db import get_conn
from ..security import same_origin
from ..services.learning import tblt
from ..services.teaching_schema import Slug

router = APIRouter(prefix='/tblt', tags=['tblt'], dependencies=[Depends(same_origin)])


class Body(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class StartBody(Body):
    language: tblt.Language
    skill_id: Annotated[str, StringConstraints(min_length=1, max_length=100)] | None = None
    template_id: Slug | None = None
    transfer: bool = False


class RunBody(Body):
    run_id: int = Field(gt=0)


class TurnBody(RunBody):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


@router.get('/templates')
def templates(language: tblt.Language):
    return tblt.public_templates(language)


@router.get('/active')
def active(language: tblt.Language):
    with closing(get_conn()) as conn:
        return tblt.active_run(conn, language)


@router.post('/start', status_code=201)
def start(body: StartBody):
    with closing(get_conn()) as conn:
        try:
            return tblt.start_task(conn, **body.model_dump())
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc


@router.post('/turn')
def turn(body: TurnBody):
    with closing(get_conn()) as conn:
        try:
            return tblt.evaluate_turn(conn, body.run_id, body.text)
        except tblt.RunNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except tblt.RunClosed as exc:
            raise HTTPException(409, str(exc)) from exc


@router.post('/stop')
def stop(body: RunBody):
    with closing(get_conn()) as conn:
        try:
            return tblt.stop_task(conn, body.run_id)
        except tblt.RunNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
