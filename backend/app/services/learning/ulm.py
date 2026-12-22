"""Deterministic learner evidence and competency state stored in SQLite."""

import json
import math
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from statistics import median
from typing import get_args

from .. import clock
from . import graph

STRANDS = get_args(graph.Strand)
_ASSISTANCE = {"independent", "assisted", "hinted", "replayed"}
_FLUENCY_MODES = ("read", "listen", "speak", "write")
_PROFICIENT = 0.80
_MASTERED = 0.95
_REVIEW_DAYS = 3.0
_REVIEW_CREDIT = 0.85


class UnknownSkillError(ValueError):
    """The language has no competency with this ID."""


def ensure(conn: sqlite3.Connection) -> None:
    """Create the ULM tables without committing the caller's transaction."""
    conn.execute("""CREATE TABLE IF NOT EXISTS learner_ability (
        language TEXT NOT NULL,
        modality TEXT NOT NULL,
        theta REAL NOT NULL DEFAULT 0.0,
        n INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (language, modality)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS skill_mastery (
        language TEXT NOT NULL,
        skill_id TEXT NOT NULL,
        mastery REAL NOT NULL,
        opportunities INTEGER NOT NULL DEFAULT 0,
        independent_ok INTEGER NOT NULL DEFAULT 0,
        last_at TEXT,
        implicit_credit REAL NOT NULL DEFAULT 0.0,
        remediation_needed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (language, skill_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS skill_opportunities (
        id TEXT PRIMARY KEY,
        at TEXT NOT NULL,
        language TEXT NOT NULL,
        skill_id TEXT NOT NULL,
        source TEXT NOT NULL,
        modality TEXT NOT NULL,
        assistance TEXT NOT NULL CHECK (assistance IN ('independent','assisted','hinted','replayed')),
        outcome INTEGER NOT NULL CHECK (outcome IN (0, 1)),
        anchor_b REAL NOT NULL DEFAULT 0.0,
        error_bucket TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}'
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS study_phases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        language TEXT NOT NULL,
        strand TEXT NOT NULL CHECK (strand IN ('input','output','form','fluency')),
        activity TEXT NOT NULL,
        active_seconds INTEGER NOT NULL CHECK (active_seconds >= 0),
        ref TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}'
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS fluency_samples (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        language TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('read','listen','speak','write')),
        genre TEXT NOT NULL DEFAULT 'general',
        units INTEGER NOT NULL DEFAULT 0,
        active_seconds INTEGER NOT NULL DEFAULT 0,
        rate_per_min REAL NOT NULL DEFAULT 0.0,
        comprehension REAL,
        repeated INTEGER NOT NULL DEFAULT 0,
        ref TEXT NOT NULL DEFAULT '',
        meta_json TEXT NOT NULL DEFAULT '{}'
    )""")


def elo_update(theta: float, n: int, b: float, y: int) -> tuple[float, int]:
    try:
        p = 1.0 / (1.0 + math.exp(b - theta))
    except OverflowError:
        p = 0.0
    k = 1.0 / (1.0 + 0.05 * n)
    theta_new = max(-4.0, min(4.0, theta + k * (y - p)))
    return round(theta_new, 4), n + 1


def bkt_update(m: float, y: int, *, g: float, s: float, t: float, apply_transit: bool = True) -> float:
    q = m * (1 - s) + (1 - m) * g
    h = m * (1 - s) / q if y == 1 else m * s / (1 - q)
    m_new = h + (1 - h) * t if apply_transit else h
    return round(max(0.01, min(0.995, m_new)), 4)


@contextmanager
def _evidence_transaction(conn: sqlite3.Connection):
    # The caller owns the outer commit. The savepoint also protects writes
    # when a caller catches an evidence error and continues its transaction.
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN")
    conn.execute("SAVEPOINT ulm_opportunity")
    try:
        yield
    except BaseException:
        if started:
            conn.execute("ROLLBACK")
        else:
            conn.execute("ROLLBACK TO ulm_opportunity")
            conn.execute("RELEASE ulm_opportunity")
        raise
    else:
        conn.execute("RELEASE ulm_opportunity")


def _require_skill(language: str, skill_id: str) -> tuple[graph.SkillGraph, graph.Node]:
    curriculum = graph.load_graph(language)
    if curriculum is not None:
        for node in curriculum.nodes:
            if node.id == skill_id:
                return curriculum, node
    raise UnknownSkillError(f"Unknown competency for {language}: {skill_id}")


def _mastery_rows(conn: sqlite3.Connection, language: str) -> dict[str, sqlite3.Row]:
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    return {row["skill_id"]: row for row in cursor.execute(
        """SELECT skill_id, mastery, opportunities, independent_ok, last_at, implicit_credit, remediation_needed
           FROM skill_mastery WHERE language = ?""", (language,),
    )}


def _elapsed_days(now: datetime, last_at: str | None) -> float | None:
    last = clock.parse(last_at)
    return (now - last) / timedelta(days=1) if last is not None else None


def _award_credit(conn, language, edges, states, now) -> None:
    # Competencies have no FSRS interval in this schema. Use the three-day review interval.
    for edge in edges:
        child = states.get(edge.child)
        elapsed = _elapsed_days(now, child["last_at"]) if child is not None else None
        if elapsed is not None and elapsed > 0:
            delta = edge.fraction * min(1.0, elapsed / _REVIEW_DAYS)
            conn.execute(
                """UPDATE skill_mastery SET implicit_credit = min(1.0, implicit_credit + ?)
                   WHERE language = ? AND skill_id = ?""", (delta, language, edge.child),
            )


def _flag_prerequisite(conn, language, edges, states, curriculum) -> None:
    priors = {node.id: node.bkt.L0 for node in curriculum.nodes}
    candidates = []
    for edge in edges:
        if edge.kind == "requires":
            child = states.get(edge.child)
            if child is None:
                candidates.append((priors[edge.child], edge.child))
            elif child["last_at"] is None or child["mastery"] < _PROFICIENT:
                candidates.append((child["mastery"], edge.child))
    if candidates:
        mastery, skill_id = min(candidates)
        conn.execute(
            """INSERT INTO skill_mastery (language, skill_id, mastery, remediation_needed)
               VALUES (?, ?, ?, 1)
               ON CONFLICT (language, skill_id) DO UPDATE SET remediation_needed = 1""",
            (language, skill_id, mastery),
        )


def _update_independent(conn, curriculum, node, modality, b, y, production, apply_transit, now, at) -> None:
    language = curriculum.language
    ability = conn.execute(
        "SELECT theta, n FROM learner_ability WHERE language = ? AND modality = ?", (language, modality),
    ).fetchone()
    theta, n = ability if ability is not None else (0.0, 0)
    theta, n = elo_update(theta, n, b, y)
    conn.execute(
        """INSERT INTO learner_ability (language, modality, theta, n, updated_at) VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (language, modality) DO UPDATE SET
               theta = excluded.theta, n = excluded.n, updated_at = excluded.updated_at""",
        (language, modality, theta, n, at),
    )

    states = _mastery_rows(conn, language)
    state = states.get(node.id)
    params = node.bkt
    mastery = bkt_update(state["mastery"] if state is not None else params.L0, y,
                         g=params.G_prod if production else params.G_rec, s=params.s,
                         t=params.T, apply_transit=apply_transit)
    remediation = state["remediation_needed"] if state is not None else 0
    if y and mastery >= _PROFICIENT:
        remediation = 0
    conn.execute(
        """INSERT INTO skill_mastery
               (language, skill_id, mastery, opportunities, independent_ok, last_at, remediation_needed)
           VALUES (?, ?, ?, 1, ?, ?, ?)
           ON CONFLICT (language, skill_id) DO UPDATE SET
               mastery = excluded.mastery, opportunities = skill_mastery.opportunities + 1,
               independent_ok = skill_mastery.independent_ok + excluded.independent_ok,
               last_at = excluded.last_at, implicit_credit = 0.0, remediation_needed = excluded.remediation_needed""",
        (language, node.id, mastery, y, at, remediation),
    )

    edges = graph.prerequisites(curriculum, node.id)
    if y:
        _award_credit(conn, language, edges, states, now)
    else:
        _flag_prerequisite(conn, language, edges, states, curriculum)


def record_opportunity(
    conn: sqlite3.Connection, *, opp_id: str, language: str, skill_id: str, source: str, outcome: bool,
    modality: str | None = None, assistance: str = "independent", anchor_b: float | None = None,
    production: bool = False, apply_transit: bool = True, error_bucket: str | None = None,
    meta: dict | None = None, now: datetime | None = None,
) -> dict:
    curriculum, node = _require_skill(language, skill_id)
    if assistance not in _ASSISTANCE:
        raise ValueError(f"Unknown assistance: {assistance}")
    if outcome not in (0, 1):
        raise ValueError("Outcome must be 0 or 1")
    if error_bucket is None:
        error_bucket = "" if outcome else node.error_bucket
    elif error_bucket and not any(bucket.id == error_bucket for bucket in curriculum.error_buckets):
        raise ValueError(f"Unknown error bucket: {error_bucket}")
    modality = node.modality if modality is None else modality
    b = node.anchor_b if anchor_b is None else anchor_b
    if not math.isfinite(b):
        raise ValueError("Anchor difficulty must be finite")
    y = int(outcome)
    now = now or clock.now()
    at = clock.stamp(now)
    meta_json = json.dumps(meta or {}, ensure_ascii=False)

    ensure(conn)
    with _evidence_transaction(conn):
        inserted = conn.execute(
            """INSERT OR IGNORE INTO skill_opportunities
                   (id, at, language, skill_id, source, modality, assistance, outcome, anchor_b, error_bucket, meta_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (opp_id, at, language, skill_id, source, modality, assistance, y, b, error_bucket, meta_json),
        )
        if inserted.rowcount == 0:
            return {"recorded": False, "duplicate": True}
        if assistance == "independent":
            _update_independent(conn, curriculum, node, modality, b, y, production, apply_transit, now, at)
    return {"recorded": True, "duplicate": False}


def record_phase(
    conn: sqlite3.Connection, *, language: str, strand: str, activity: str, active_seconds: int,
    ref: str = "", meta: dict | None = None, now: datetime | None = None,
) -> int:
    if strand not in STRANDS or type(active_seconds) is not int or active_seconds < 0:
        raise ValueError("A phase needs a valid strand and nonnegative whole seconds")
    ensure(conn)
    return conn.execute(
        """INSERT INTO study_phases (at, language, strand, activity, active_seconds, ref, meta_json)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (clock.stamp(now), language, strand, activity, active_seconds, ref, json.dumps(meta or {}, ensure_ascii=False)),
    ).lastrowid


def _window(now: datetime, days: int) -> tuple[str, str]:
    return clock.stamp(now - timedelta(days=days)), clock.stamp(now)


def strand_balance(conn: sqlite3.Connection, language: str, days: int = 7, now: datetime | None = None) -> dict:
    ensure(conn)
    seconds = dict(conn.execute(
        """SELECT strand, sum(active_seconds) FROM study_phases
           WHERE language = ? AND at BETWEEN ? AND ? GROUP BY strand""",
        (language, *_window(now or clock.now(), days)),
    ))
    total = sum(seconds.values())
    strands = {}
    for strand in STRANDS:
        duration = seconds.get(strand, 0)
        strands[strand] = {
            "minutes": duration / 60,
            "pct": 100 * duration / total if total else 0.0,
            "target_pct": 25,
            "deficit_minutes": max(0.0, (total / 4 - duration) / 60),
        }
    most_deficient = max(STRANDS, key=lambda strand: strands[strand]["deficit_minutes"])
    return {"days": days, "total_minutes": total / 60, "strands": strands,
            "most_deficient": most_deficient if strands[most_deficient]["deficit_minutes"] > 0 else None}


def error_profile(conn: sqlite3.Connection, language: str, days: int = 14, now: datetime | None = None) -> list[dict]:
    curriculum = graph.load_graph(language)
    if curriculum is None:
        return []
    ensure(conn)
    args = (language, *_window(now or clock.now(), days))
    counts = Counter(dict(conn.execute(
        """SELECT error_bucket, count(*) FROM skill_opportunities
           WHERE language = ? AND outcome = 0 AND at BETWEEN ? AND ? GROUP BY error_bucket""", args,
    )))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'study_events' AND type = 'table'").fetchone():
        rows = conn.execute(
            """SELECT data_json FROM study_events
               WHERE language = ? AND kind = 'listening_cause' AND at BETWEEN ? AND ?""", args,
        )
        causes = curriculum.mappings.listening_causes
        for (data_json,) in rows:
            for item in json.loads(data_json or "{}").get("items") or []:
                bucket = causes.get(item.get("cause"))
                if bucket is not None:
                    counts[bucket] += 1

    total = sum(counts[bucket.id] for bucket in curriculum.error_buckets)
    return [
        {"bucket": bucket.id, "label": bucket.label, "count": counts[bucket.id],
         "share": counts[bucket.id] / total if total else 0.0,
         "remedy_strand": bucket.remedy_strand, "remedy_hint": bucket.remedy_hint}
        for bucket in sorted(curriculum.error_buckets, key=lambda bucket: -counts[bucket.id])
    ]


def _node_states(conn, curriculum) -> dict[str, dict]:
    if curriculum is None:
        return {}
    rows = _mastery_rows(conn, curriculum.language)
    states = {}
    for node in curriculum.nodes:
        row = rows.get(node.id)
        state = dict(row) if row is not None else {
            "skill_id": node.id, "mastery": node.bkt.L0, "opportunities": 0, "independent_ok": 0,
            "last_at": None, "implicit_credit": 0.0, "remediation_needed": 0,
        }
        if state["remediation_needed"]:
            status = "remediation"
        elif state["last_at"] is None:
            status = "unknown"
        elif state["mastery"] >= _MASTERED:
            status = "mastered"
        elif state["mastery"] >= _PROFICIENT:
            status = "proficient"
        else:
            status = "emerging"
        states[node.id] = {**node.model_dump(), **state, "status": status}
    return states


def _abilities(conn, language, curriculum) -> dict[str, dict]:
    modalities = sorted({node.modality for node in curriculum.nodes}) if curriculum is not None else []
    abilities = {modality: {"theta": 0.0, "n": 0, "updated_at": None} for modality in modalities}
    for modality, theta, n, at in conn.execute(
        "SELECT modality, theta, n, updated_at FROM learner_ability WHERE language = ? ORDER BY modality",
        (language,),
    ):
        abilities[modality] = {"theta": theta, "n": n, "updated_at": at}
    return abilities


def _frontier(curriculum, states, abilities, errors, now, *, track=None, blend_everyday=True) -> dict:
    remediation, due_review, eligible_new, locked = [], [], [], []
    if curriculum is None:
        return {"remediation": remediation, "due_review": due_review, "eligible_new": eligible_new, "locked": locked}
    nodes = graph.track_nodes(curriculum, track, blend_everyday=blend_everyday) if track else curriculum.nodes
    due_ids = set()
    for skill_id, state in states.items():
        elapsed = _elapsed_days(now, state["last_at"])
        if (state["mastery"] >= _PROFICIENT and elapsed is not None and elapsed >= _REVIEW_DAYS
                and state["implicit_credit"] < _REVIEW_CREDIT):
            due_ids.add(skill_id)

    error_counts = {entry["bucket"]: entry["count"] for entry in errors}
    rankings = {}
    for node in nodes:
        state = states[node.id]
        if state["remediation_needed"]:
            remediation.append(state)
        if node.id in due_ids:
            due_review.append(state)
        edges = graph.prerequisites(curriculum, node.id)
        requires = [edge.child for edge in edges if edge.kind == "requires"]
        missing = [child for child in requires if states[child]["mastery"] < _PROFICIENT]
        if missing and node.tier > 1:
            locked.append({**state, "missing_prereqs": missing})
        if state["mastery"] < _PROFICIENT and not missing and (requires or node.tier == 1):
            covered_due_credit = math.fsum(edge.fraction for edge in edges if edge.child in due_ids)
            error_priority = error_counts.get(node.error_bucket, 0)
            distance = abs(node.anchor_b - abilities[node.modality]["theta"])
            rankings[node.id] = (-covered_due_credit, -error_priority, distance, node.tier, node.id)
            eligible_new.append(state)

    remediation.sort(key=lambda state: (state["mastery"], state["id"]))
    due_review.sort(key=lambda state: (state["last_at"], state["id"]))
    eligible_new.sort(key=lambda state: rankings[state["id"]])
    locked.sort(key=lambda state: (state["tier"], state["id"]))
    return {"remediation": remediation, "due_review": due_review, "eligible_new": eligible_new, "locked": locked}


def frontier(
    conn: sqlite3.Connection, language: str, *, track: str | None = None, blend_everyday: bool = True,
    now: datetime | None = None,
) -> dict:
    now = now or clock.now()
    curriculum = graph.load_graph(language)
    ensure(conn)
    return _frontier(curriculum, _node_states(conn, curriculum), _abilities(conn, language, curriculum),
                     error_profile(conn, language, now=now), now, track=track, blend_everyday=blend_everyday)


def _fluency(conn, language, now) -> dict:
    rates = {mode: [] for mode in _FLUENCY_MODES}
    for mode, rate in conn.execute(
        "SELECT mode, rate_per_min FROM fluency_samples WHERE language = ? AND at <= ? ORDER BY at DESC, id DESC",
        (language, clock.stamp(now)),
    ):
        rates[mode].append(rate)
    return {mode: {"latest_rate": samples[0] if samples else None, "median_rate": median(samples) if samples else None}
            for mode, samples in rates.items()}


def dashboard(conn: sqlite3.Connection, language: str, now: datetime | None = None) -> dict:
    now = now or clock.now()
    curriculum = graph.load_graph(language)
    ensure(conn)
    states = _node_states(conn, curriculum)
    abilities = _abilities(conn, language, curriculum)
    errors = error_profile(conn, language, now=now)
    return {"abilities": abilities, "strands": strand_balance(conn, language, now=now), "errors": errors,
            "frontier": _frontier(curriculum, states, abilities, errors, now), "fluency": _fluency(conn, language, now),
            "nodes": list(states.values())}


def graph_state(conn: sqlite3.Connection, language: str) -> dict | None:
    curriculum = graph.load_graph(language)
    if curriculum is None:
        return None
    ensure(conn)
    return {"language": language, "nodes": list(_node_states(conn, curriculum).values()),
            "edges": [edge.model_dump() for edge in curriculum.edges]}


def clear_remediation(conn: sqlite3.Connection, language: str, skill_id: str) -> bool:
    _require_skill(language, skill_id)
    ensure(conn)
    cursor = conn.execute(
        "UPDATE skill_mastery SET remediation_needed = 0 WHERE language = ? AND skill_id = ? AND remediation_needed = 1",
        (language, skill_id),
    )
    return cursor.rowcount > 0
