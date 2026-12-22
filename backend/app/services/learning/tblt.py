"""Authored task contracts and deterministic output-practice scoring."""
import json
import logging
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, field_validator, model_validator

from .. import clock
from ..teaching_schema import Slug
from . import fluency, ulm

Language = Literal['en', 'ja']
TaskType = Literal['info_gap', 'reasoning_gap', 'pragmatic_register', 'forced_target']
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_DIRECTORY = Path(__file__).resolve().parents[2] / 'data' / 'curriculum'
_PUBLIC_SLOTS = {'required_slots': {'__all__': {'patterns'}}}
_TEMPLATE_SUMMARY = {'id', 'language', 'template_type', 'primary_skill', 'title', 'goal'}
_log = logging.getLogger(__name__)


class RunNotFound(LookupError):
    pass


class RunClosed(ValueError):
    pass


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Slot(Contract):
    id: Slug
    label: Text
    patterns: list[Text] = Field(min_length=1)
    kind: Literal['fact', 'form']

    @field_validator('patterns')
    @classmethod
    def valid_regexes(cls, patterns):
        for pattern in patterns:
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                raise ValueError(f'Invalid slot pattern: {exc}') from exc
            if compiled.search(''):
                raise ValueError('A required slot cannot match empty input')
        return patterns


class Scenario(Contract):
    learner_brief: Text
    learner_facts: list[Text] = Field(min_length=1)
    required_slots: list[Slot] = Field(min_length=2)

    @model_validator(mode='after')
    def slot_contract(self):
        if len({slot.id for slot in self.required_slots}) != len(self.required_slots):
            raise ValueError('Slot IDs must be unique within a scenario')
        if {slot.kind for slot in self.required_slots} != {'fact', 'form'}:
            raise ValueError('A scenario must check both facts and forms')
        return self


class Template(Scenario):
    id: Slug
    language: Language
    template_type: TaskType
    primary_skill: Text
    title: Text
    partner_role: Text
    world_state: Text
    goal: Text
    decisive_contrast: Text
    elicit_directive: Text
    recast_line: Text
    transfer_variant: Scenario
    opening_line: Text


@lru_cache(maxsize=2)
def _templates(language: str) -> dict[str, Template]:
    if language not in ('en', 'ja'):
        raise ValueError('TBLT is available for en and ja')
    templates = TypeAdapter(list[Template]).validate_json(
        (_DIRECTORY / f'tblt_{language}.json').read_bytes()
    )
    by_id = {item.id: item for item in templates}
    if len(by_id) != len(templates) or any(item.language != language for item in templates):
        raise ValueError('Invalid TBLT template IDs or languages')
    return by_id


def list_templates(language: str) -> list[dict]:
    """Return validated contracts for server-side consumers."""
    return [item.model_dump() for item in _templates(language).values()]


def public_templates(language: str) -> list[dict]:
    return [item.model_dump(include=_TEMPLATE_SUMMARY) for item in _templates(language).values()]


def _runs_exist(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tblt_runs'").fetchone() is not None


def _least_recent_template(conn, language, template_ids):
    recent = dict(conn.execute("""SELECT template_id, MAX(id) FROM tblt_runs
                                  WHERE language = ? GROUP BY template_id""", (language,))) if _runs_exist(conn) else {}
    return min(template_ids, key=lambda ident: (recent.get(ident, 0), ident))


def recommend_template(conn, language, skill_ids) -> dict | None:
    templates = list_templates(language) if language in ('en', 'ja') else []
    if not templates:
        return None
    for skill_id in skill_ids:
        matches = [item for item in templates if item['primary_skill'] == skill_id]
        if matches:
            templates = matches
            break
    ident = _least_recent_template(conn, language, (item['id'] for item in templates))
    return next(item for item in templates if item['id'] == ident)


def _ensure_runs(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS tblt_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        language TEXT NOT NULL,
        template_id TEXT NOT NULL,
        primary_skill TEXT NOT NULL,
        is_transfer INTEGER NOT NULL DEFAULT 0,
        stage TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        log_json TEXT NOT NULL DEFAULT '[]',
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        ended_at TEXT,
        outcome TEXT
    )""")


@contextmanager
def _write(conn):
    if not conn.in_transaction:
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            _ensure_runs(conn)
            yield
        return

    # Preserve the caller's transaction while rolling back partial task writes.
    conn.execute('SAVEPOINT tblt_write')
    try:
        _ensure_runs(conn)
        yield
    except BaseException:
        conn.execute('ROLLBACK TO tblt_write')
        raise
    finally:
        conn.execute('RELEASE tblt_write')


def _row(conn, query, params):
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(query, params).fetchone()


def _get_run(conn, run_id):
    row = _row(conn, 'SELECT * FROM tblt_runs WHERE id = ?', (run_id,))
    if row is None:
        raise RunNotFound('TBLT run not found')
    return row


def _scenario(template, is_transfer):
    return template.transfer_variant if is_transfer else template


def _directives(template, stage):
    if stage == 'awaiting_first':
        return {'partner_directive': f'Say the opening line and wait for the learner: {template.opening_line}'}
    if stage == 'elicit':
        return {'partner_directive': template.elicit_directive}
    if stage == 'recast':
        return {
            'recast_line': template.recast_line,
            'partner_directive': (
                f'Recast naturally using this line: {template.recast_line} '
                'Fill any bracketed cues with the current scenario details, then invite the learner '
                'to say the full reply back.'
            ),
        }
    return {}


def _view(row, template, last_turn=None):
    scenario = _scenario(template, row['is_transfer'])
    result = {key: row[key] for key in row.keys() if key != 'log_json'}
    result['is_transfer'] = bool(row['is_transfer'])
    result.update(template.model_dump(include=_TEMPLATE_SUMMARY - {'id'}))
    result.update(scenario.model_dump(
        include={'learner_brief', 'learner_facts', 'required_slots'}, exclude=_PUBLIC_SLOTS
    ))
    result['opening_line'] = template.opening_line
    result['partner_role'] = template.partner_role
    result['mastery_eligible'] = row['outcome'] == 'independent_pass'
    result['transfer_available'] = row['stage'] == 'completed' and not row['is_transfer'] and row['outcome'] != 'stopped'
    if last_turn is None:
        log = json.loads(row['log_json'])
        last_turn = log[-1] if log else {}
    result.update({key: last_turn[key] for key in ('fact_ok', 'form_ok', 'missing_slots') if key in last_turn})
    result.update(_directives(template, row['stage']))
    return result


def start_task(conn, language: str, *, skill_id: str | None = None,
               template_id: str | None = None, transfer: bool = False) -> dict:
    templates = _templates(language)
    if template_id is not None and template_id not in templates:
        raise ValueError('Unknown template for this language')
    candidates = [item for item in templates.values() if item.primary_skill == skill_id]
    with _write(conn):
        now = clock.stamp()
        conn.execute("""UPDATE tblt_runs SET stage = 'completed', outcome = 'stopped',
                        ended_at = ?, updated_at = ? WHERE language = ? AND ended_at IS NULL""",
                     (now, now, language))
        if template_id is None:
            template_id = _least_recent_template(conn, language, (item.id for item in candidates or templates.values()))
        template = templates[template_id]
        run_id = conn.execute("""INSERT INTO tblt_runs
            (language, template_id, primary_skill, is_transfer, stage, started_at, updated_at)
            VALUES (?, ?, ?, ?, 'awaiting_first', ?, ?)""",
                              (language, template_id, template.primary_skill, int(transfer), now, now)).lastrowid
        return _view(_get_run(conn, run_id), template)


def active_run(conn, language: str) -> dict | None:
    if language not in ('en', 'ja') or not _runs_exist(conn):
        return None
    row = _row(conn, """SELECT * FROM tblt_runs WHERE language = ? AND ended_at IS NULL
                        ORDER BY id DESC LIMIT 1""", (language,))
    return _view(row, _templates(language)[row['template_id']]) if row is not None else None


def completed_today(conn, language, start, end) -> bool:
    return _runs_exist(conn) and conn.execute(
        """SELECT 1 FROM tblt_runs WHERE language = ? AND stage = 'completed' AND outcome <> 'stopped'
           AND ended_at BETWEEN ? AND ? LIMIT 1""", (language, start, end)).fetchone() is not None


def _match(template, is_transfer, learner_text):
    text = learner_text
    flags = re.IGNORECASE if template.language == 'en' else 0
    if template.language == 'ja':
        text = unicodedata.normalize('NFKC', text)
    missing = [slot for slot in _scenario(template, is_transfer).required_slots
               if not any(re.search(pattern, text, flags) for pattern in slot.patterns)]
    return {
        'fact_ok': all(slot.kind != 'fact' for slot in missing),
        'form_ok': all(slot.kind != 'form' for slot in missing),
        'missing_slots': [slot.id for slot in missing],
    }


_SUCCESS = {'awaiting_first': 'independent_pass', 'elicit': 'prompted_repair', 'recast': 'recast_uptake'}
_NEXT = {'awaiting_first': 'elicit', 'elicit': 'recast', 'recast': 'completed'}


def migrate_legacy_phases(conn):
    # The original TBLT ledger predates the shared ULM/fluency schema.
    columns = {row[1] for row in conn.execute('PRAGMA table_info(study_phases)')}
    if 'ended_at' in columns and 'at' not in columns:
        conn.execute('ALTER TABLE study_phases RENAME TO tblt_legacy_phases')
        fluency.ensure_phases(conn)
        conn.execute("""INSERT INTO study_phases (id, at, language, strand, activity, active_seconds)
                        SELECT id, ended_at, language, strand, activity, active_seconds FROM tblt_legacy_phases""")
        conn.execute('DROP TABLE tblt_legacy_phases')


def _record_output(conn, row, ended_at):
    migrate_legacy_phases(conn)
    fluency.ensure_phases(conn)
    fluency.record_phase(conn, row['language'], 'output', 'tblt', 90, f"tblt:{row['id']}", {}, ended_at)


def evaluate_turn(conn, run_id: int, learner_text: str) -> dict:
    with _write(conn):
        row = _get_run(conn, run_id)
        if row['ended_at'] is not None:
            raise RunClosed('TBLT run is closed')
        template = _templates(row['language'])[row['template_id']]
        result = _match(template, row['is_transfer'], learner_text)
        previous = row['stage']
        if result['fact_ok'] and result['form_ok']:
            stage, outcome = 'completed', _SUCCESS[previous]
        else:
            stage = _NEXT[previous]
            outcome = 'needs_review' if stage == 'completed' else None
        now = clock.stamp()
        log = json.loads(row['log_json'])
        log.append({'text': learner_text, 'stage': stage, 'outcome': outcome, **result})
        conn.execute("""UPDATE tblt_runs SET stage = ?, outcome = ?, updated_at = ?, ended_at = ?,
                        attempts = attempts + 1, log_json = ? WHERE id = ?""",
                     (stage, outcome, now, now if outcome else None, json.dumps(log, ensure_ascii=False), run_id))
        if stage == 'completed':
            _record_output(conn, row, now)
            try:
                independent = outcome == 'independent_pass'
                ulm.record_opportunity(conn, opp_id=f'tblt:{run_id}', language=row['language'],
                                       skill_id=row['primary_skill'], source='tblt', outcome=independent,
                                       assistance='independent' if independent else 'assisted', production=True)
            except Exception:
                _log.warning('Could not record TBLT evidence', exc_info=True)
        return _view(_get_run(conn, run_id), template, result)


def active_prompt_block(conn, language: str, *, completed: dict | None = None) -> str:
    run = completed if completed is not None else active_run(conn, language)
    if run is None:
        return ''
    template = _templates(language)[run['template_id']]
    missing = set(run.get('missing_slots', []))
    labels = [slot['label'] for slot in run['required_slots'] if slot['id'] in missing]
    if run['stage'] == 'completed':
        closing = {
            'independent_pass': '确认学习者独立完成任务。',
            'prompted_repair': '确认学习者在引导后完成任务。',
            'recast_uptake': '确认学习者在示范后完成任务。',
            'needs_review': '指出仍需复习的要点。',
        }[run['outcome']]
        directive = f'{closing}用目标语言简短收尾，结束当前任务。'
    else:
        directive = run['partner_directive']
    if labels:
        directive += f' Missing evidence: {"、".join(labels)}.'
    if run['stage'] == 'recast':
        directive += f' Current scenario: {"; ".join(run["learner_facts"])}.'
    return '\n'.join((
        f'【当前微任务对话】角色：{template.partner_role}。情境：{template.world_state}',
        f'目标：{template.goal}',
        f'当前阶段指令：{run["stage"]} — {directive}',
        '防跑偏死规则：只扮演当前角色，用目标语言回应。每轮只做当前一步。'
        '引导阶段只追问缺口，示范阶段才给重述。评分和推进只由任务引擎决定。',
    ))


def stop_task(conn, run_id: int) -> dict:
    with _write(conn):
        now = clock.stamp()
        conn.execute("""UPDATE tblt_runs SET stage = 'completed', outcome = 'stopped',
                        ended_at = ?, updated_at = ? WHERE id = ? AND ended_at IS NULL""", (now, now, run_id))
        row = _get_run(conn, run_id)
        return _view(row, _templates(row['language'])[row['template_id']])
