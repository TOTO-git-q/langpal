"""Same-origin endpoints for the learner model."""

from contextlib import closing
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from ..db import get_conn
from ..security import same_origin
from ..services import clock
from ..services.languages import LanguageTag
from ..services.learning import ulm
from ..services.learning.graph import Strand

router = APIRouter(prefix="/ulm", tags=["ulm"], dependencies=[Depends(same_origin)])


class Phase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: LanguageTag
    strand: Strand
    activity: str
    active_seconds: int = Field(ge=0, strict=True)
    ref: str = ""


class RemediationClear(BaseModel):
    model_config = ConfigDict(extra="forbid")

    language: LanguageTag
    skill_id: str


@router.get("/dashboard")
def dashboard(language: LanguageTag):
    with closing(get_conn()) as conn:
        return ulm.dashboard(conn, language)


@router.get("/graph")
def graph(language: LanguageTag):
    with closing(get_conn()) as conn:
        state = ulm.graph_state(conn, language)
    if state is None:
        raise HTTPException(404, "Competency graph is unavailable for this language")
    return state


@router.get("/strands")
def strands(language: LanguageTag, days: Annotated[int, Query(ge=1)] = 7):
    with closing(get_conn()) as conn:
        return ulm.strand_balance(conn, language, days)


@router.get("/errors")
def errors(language: LanguageTag, days: Annotated[int, Query(ge=1)] = 14):
    with closing(get_conn()) as conn:
        return ulm.error_profile(conn, language, days)


@router.post("/phase")
def phase(body: Phase):
    now = clock.now()
    with closing(get_conn()) as conn, conn:
        ulm.record_phase(conn, **body.model_dump(), now=now)
        return ulm.strand_balance(conn, body.language, now=now)


@router.post("/remediation/clear")
def remediation_clear(body: RemediationClear):
    with closing(get_conn()) as conn, conn:
        try:
            return {"cleared": ulm.clear_remediation(conn, body.language, body.skill_id)}
        except ulm.UnknownSkillError as error:
            raise HTTPException(404, str(error)) from None
