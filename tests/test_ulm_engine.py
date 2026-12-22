"""Competency DAG, learner evidence, and ULM API behavior."""

import json
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
from app.routers import ulm as routes
from app.services import clock
from app.services.learning import graph, store, ulm

NOW = datetime(2026, 5, 18, 12)
VOCAB = "en.f.core_vocab"
PHONOLOGY = "en.f.phonology_stress"
CONNECTED = "en.d.connected_listening"
DISCUSSION = "en.t.writing_discussion"
ASSEMBLY = "en.d.sentence_assembly"
CLAIM = "en.d.claim_evidence"
COLLOCATIONS = "en.f.collocations"


def authored(language="en"):
    path = ROOT / "backend/app/data/curriculum" / f"graph_{language}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def probe(conn, skill_id, opp_id, *, outcome=True, language="en", now=NOW, **kwargs):
    return ulm.record_opportunity(conn, opp_id=opp_id, language=language, skill_id=skill_id,
                                  source=kwargs.pop("source", "test"), outcome=outcome, now=now, **kwargs)


class GraphTests(unittest.TestCase):
    def test_loads_both_languages_and_clears_cache(self):
        for language in ("en", "ja"):
            with self.subTest(language=language):
                first = graph.load_graph(language)
                self.assertEqual(first.language, language)
                self.assertEqual(len(first.nodes), 24)
                self.assertEqual(len(first.error_buckets), 7)
                self.assertIs(graph.load_graph(language), first)
                graph.reload()
                self.assertIsNot(graph.load_graph(language), first)
        self.assertIsNone(graph.load_graph("de"))
        self.assertIsNone(graph.load_graph("../en"))

    def test_edges_point_from_the_dependent_to_its_prerequisite(self):
        curriculum = graph.load_graph("en")
        edges = graph.prerequisites(curriculum, CONNECTED)
        self.assertEqual({(edge.child, edge.kind) for edge in edges},
                         {(PHONOLOGY, "requires"), (VOCAB, "encompasses")})
        self.assertEqual(graph.prerequisites(curriculum, CONNECTED, only_requires=True), [edges[0]])
        self.assertIn(edges[0], graph.dependents(curriculum, PHONOLOGY))
        self.assertEqual(graph.prerequisites(curriculum, PHONOLOGY), [])

    def test_longest_prefix_and_type_and_cause_mappings(self):
        self.assertEqual(graph.resolve_lesson_skill("en", "writing-email-register-2"), "en.d.register_tone")
        self.assertEqual(graph.resolve_lesson_skill("en", "writing-email-2"), "en.t.writing_email_task")
        self.assertEqual(graph.resolve_lesson_skill("ja", "vocab-context-adverbs-3"), "ja.f.collocation_usage")
        self.assertEqual(graph.resolve_type_skill("ja", "listening", "jlpt_response"), "ja.d.speaker_attitude")
        self.assertEqual(graph.resolve_type_skill("en", "reading", "detail"), "en.t.reading_daily_info")
        self.assertEqual(graph.resolve_cause_bucket("en", "not_heard"), "phonology_decoding")
        self.assertIsNone(graph.resolve_lesson_skill("en", "missing"))
        self.assertIsNone(graph.resolve_lesson_skill("de", "writing-email"))
        self.assertIsNone(graph.resolve_type_skill("en", "speaking", "detail"))
        self.assertIsNone(graph.resolve_type_skill("ja", "reading", "jlpt_response"))
        self.assertIsNone(graph.resolve_cause_bucket("ja", "unmapped"))

    def test_track_filter_normalizes_and_blends_everyday(self):
        for language, exam, everyday_only in (
            ("en", "ielts", "en.t.everyday_errands"),
            ("ja", "n1", "ja.t.everyday_life"),
        ):
            with self.subTest(language=language):
                curriculum = graph.load_graph(language)
                everyday = graph.track_nodes(curriculum, f"{language}-everyday", blend_everyday=False)
                self.assertEqual(everyday, graph.track_nodes(curriculum, "everyday"))
                self.assertTrue(all("everyday" in node.tracks for node in everyday))
                self.assertIn(everyday_only, {node.id for node in graph.track_nodes(curriculum, exam)})
                self.assertNotIn(everyday_only, {
                    node.id for node in graph.track_nodes(curriculum, exam, blend_everyday=False)
                })

    def test_nested_schema_and_references_are_strict(self):
        cases = (
            (("nodes", 0, "unexpected"), None),
            (("nodes", 0, "bkt", "L0"), "0.3"),
            (("nodes", 0, "bkt", "T"), 1.1),
            (("nodes", 0, "error_bucket"), "missing"),
            (("edges", 0, "parent"), "missing"),
            (("edges", 0, "child"), "missing"),
            (("edges", 0, "kind"), "optional"),
            (("edges", 0, "fraction"), 0),
            (("edges", 0, "fraction"), 1.1),
            (("error_buckets", 0, "remedy_strand"), "review"),
            (("mappings", "unknown"), {}),
            (("mappings", "lesson_prefixes", 0, "skill"), "missing"),
            (("mappings", "reading_types", "detail"), "missing"),
            (("mappings", "listening_causes", "not_heard"), "missing"),
        )
        for keys, value in cases:
            with self.subTest(keys=keys, value=value):
                data = authored()
                target = data
                for key in keys[:-1]:
                    target = target[key]
                target[keys[-1]] = value
                with self.assertRaises(ValidationError):
                    graph.SkillGraph.model_validate(data)

    def test_rejects_self_cycle_and_multi_node_cycle_through_loader(self):
        for child in (PHONOLOGY, CONNECTED):
            with self.subTest(child=child):
                data = authored()
                data["edges"].append({"parent": PHONOLOGY, "child": child, "kind": "encompasses", "fraction": 1})
                graph.reload()
                with patch.object(Path, "read_bytes", return_value=json.dumps(data).encode("utf-8")):
                    with self.assertRaisesRegex(ValueError, "^Competency graph contains a cycle$"):
                        graph.load_graph("en")
                self.assertEqual(len(graph.load_graph("en").nodes), 24)


class MathTests(unittest.TestCase):
    def test_pelanek_elo_rounding_decay_and_clamp(self):
        self.assertEqual(ulm.elo_update(0, 0, 0, 1), (0.5, 1))
        self.assertEqual(ulm.elo_update(0.5, 1, 0, 1), (0.8596, 2))
        self.assertEqual(ulm.elo_update(0.5, 1, 0, 0), (-0.0928, 2))
        self.assertEqual(ulm.elo_update(3.9, 0, 10, 1), (4.0, 1))
        self.assertEqual(ulm.elo_update(-3.9, 0, -10, 0), (-4.0, 1))
        self.assertEqual(ulm.elo_update(0, 0, 1000, 0), (0.0, 1))

    def test_bkt_exact_recognition_sequence_and_failure(self):
        params = dict(g=0.25, s=0.10, t=0.10)
        mastery = 0.30
        for expected in (0.6461, 0.8811, 0.9675):
            mastery = ulm.bkt_update(mastery, 1, **params)
            self.assertEqual(mastery, expected)
        self.assertEqual(ulm.bkt_update(0.30, 0, **params), 0.1486)
        self.assertEqual(ulm.bkt_update(0.30, 1, **params, apply_transit=False), 0.6067)
        self.assertEqual(ulm.bkt_update(0.30, 1, g=0.05, s=0.10, t=0.10), 0.8967)
        self.assertEqual(ulm.bkt_update(0.0, 0, **params, apply_transit=False), 0.01)
        self.assertEqual(ulm.bkt_update(1.0, 1, **params), 0.995)


class EngineTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        ulm.ensure(self.conn)

    def practice(self, skill_id, opp_id, **kwargs):
        return probe(self.conn, skill_id, opp_id, **kwargs)

    def mastery(self, skill_id, language="en"):
        return self.conn.execute(
            """SELECT mastery, opportunities, independent_ok, last_at, implicit_credit, remediation_needed
               FROM skill_mastery WHERE language = ? AND skill_id = ?""", (language, skill_id),
        ).fetchone()

    def test_schema_is_idempotent_and_preserves_other_work(self):
        self.conn.execute("CREATE TABLE existing (value TEXT)")
        self.conn.execute("INSERT INTO existing VALUES ('pending')")
        ulm.ensure(self.conn)
        ulm.ensure(self.conn)
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT * FROM existing").fetchall(), [])
        self.assertEqual({row[0] for row in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )}, {"existing", "learner_ability", "skill_mastery", "skill_opportunities", "study_phases", "fluency_samples"})

    def test_opportunity_dedup_preserves_evidence_and_all_derived_state(self):
        self.assertEqual(self.practice(CONNECTED, "first", outcome=False),
                         {"recorded": True, "duplicate": False})
        snapshot = self.conn.execute("SELECT * FROM skill_mastery ORDER BY skill_id").fetchall()
        ability = self.conn.execute("SELECT * FROM learner_ability").fetchall()
        self.conn.commit()
        self.assertEqual(self.practice(CONNECTED, "first"), {"recorded": False, "duplicate": True})
        self.assertEqual(self.conn.execute("SELECT outcome FROM skill_opportunities").fetchall(), [(0,)])
        self.assertEqual(self.conn.execute("SELECT * FROM skill_mastery ORDER BY skill_id").fetchall(), snapshot)
        self.assertEqual(self.conn.execute("SELECT * FROM learner_ability").fetchall(), ability)

    def test_all_nonindependent_assistance_logs_without_promoting_or_flagging(self):
        for assistance in ("assisted", "hinted", "replayed"):
            self.practice(CONNECTED, assistance + "-ok", assistance=assistance)
            self.practice(CONNECTED, assistance + "-failed", assistance=assistance, outcome=False)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM skill_opportunities").fetchone(), (6,))
        self.assertEqual(self.conn.execute("SELECT * FROM learner_ability").fetchall(), [])
        self.assertEqual(self.conn.execute("SELECT * FROM skill_mastery").fetchall(), [])

    def test_defaults_and_overrides_keep_elo_modality_and_bkt_skill_separate(self):
        self.practice(VOCAB, "prod", modality="reading", anchor_b=0, production=True, apply_transit=False,
                      source="lesson", meta={"item": 1})
        self.assertEqual(self.mastery(VOCAB), (0.8852, 1, 1, clock.stamp(NOW), 0.0, 0))
        self.assertEqual(self.conn.execute(
            "SELECT language, modality, theta, n FROM learner_ability"
        ).fetchone(), ("en", "reading", 0.5, 1))
        self.assertEqual(self.conn.execute(
            "SELECT source, modality, anchor_b, error_bucket, meta_json FROM skill_opportunities"
        ).fetchone(), ("lesson", "reading", 0.0, "", '{"item": 1}'))
        self.practice(VOCAB, "rec")
        self.practice("ja.f.mora_duration", "ja", language="ja")
        self.assertEqual(self.mastery(VOCAB)[1:3], (2, 2))
        self.assertEqual(self.conn.execute(
            "SELECT language, modality, n FROM learner_ability ORDER BY language, modality"
        ).fetchall(), [("en", "reading", 1), ("en", "vocab_grammar", 1), ("ja", "listening", 1)])

    def test_interrupted_evidence_rolls_back_insertion_elo_and_keeps_caller_work(self):
        self.conn.execute("""CREATE TRIGGER fail_movement BEFORE INSERT ON skill_mastery
                          BEGIN SELECT RAISE(ABORT, 'forced mastery failure'); END""")
        self.conn.execute("CREATE TABLE existing (value TEXT)")
        self.conn.execute("INSERT INTO existing VALUES ('pending')")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "forced mastery failure"):
            self.practice(VOCAB, "retry")
        for table in ("learner_ability", "skill_opportunities", "skill_mastery"):
            self.assertEqual(self.conn.execute(f"SELECT count(*) FROM {table}").fetchone(), (0,))
        self.assertEqual(self.conn.execute("SELECT * FROM existing").fetchall(), [("pending",)])
        self.conn.execute("DROP TRIGGER fail_movement")
        self.assertTrue(self.practice(VOCAB, "retry")["recorded"])
        self.conn.rollback()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM skill_opportunities").fetchone(), (0,))
        self.assertEqual(self.conn.execute("SELECT * FROM existing").fetchall(), [])

    def test_independent_probe_leaves_commit_to_caller(self):
        self.practice(VOCAB, "uncommitted")
        self.conn.rollback()
        self.assertIsNone(self.mastery(VOCAB))
        self.assertEqual(self.conn.execute("SELECT * FROM skill_opportunities").fetchall(), [])

    def test_fire_prorates_caps_and_resets_without_promoting_children(self):
        t0 = NOW - timedelta(days=1, hours=12)
        self.practice(PHONOLOGY, "phonology", now=t0)
        self.practice(VOCAB, "vocab", now=t0)
        self.practice(CONNECTED, "early")
        self.assertAlmostEqual(self.mastery(PHONOLOGY)[4], 0.225)
        self.assertAlmostEqual(self.mastery(VOCAB)[4], 0.125)
        later = NOW + timedelta(days=2)
        for index in range(4):
            self.practice(CONNECTED, f"later-{index}", now=later)
        self.assertEqual(self.mastery(PHONOLOGY), (0.6461, 1, 1, clock.stamp(t0), 1.0, 0))
        self.assertEqual(self.mastery(VOCAB), (0.6461, 1, 1, clock.stamp(t0), 1.0, 0))
        self.practice(PHONOLOGY, "assisted-review", assistance="assisted", now=later)
        self.assertEqual(self.mastery(PHONOLOGY)[4], 1.0)
        self.practice(PHONOLOGY, "direct-review", now=later)
        self.assertEqual(self.mastery(PHONOLOGY), (0.8811, 2, 2, clock.stamp(later), 0.0, 0))
        self.assertEqual(self.mastery(VOCAB)[4], 1.0)

    def test_fire_skips_unpracticed_and_does_not_propagate_transitively(self):
        self.practice(CONNECTED, "failure", outcome=False)
        self.assertEqual(self.mastery(PHONOLOGY), (0.30, 0, 0, None, 0.0, 1))
        self.practice(CONNECTED, "success")
        self.assertEqual(self.mastery(PHONOLOGY)[4], 0.0)
        self.assertIsNone(self.mastery(VOCAB))
        earlier = NOW - timedelta(days=3)
        self.practice(PHONOLOGY, "direct", now=earlier)
        self.practice("en.d.speaker_intent", "parent-of-parent")
        self.assertEqual(self.mastery(PHONOLOGY)[4], 0.0)

    def test_remediation_flags_only_weakest_required_skill_and_clears_after_success(self):
        self.practice(COLLOCATIONS, "low-encompassed", outcome=False)
        self.practice(ASSEMBLY, "emerging")
        self.practice(DISCUSSION, "downstream", outcome=False)
        self.assertEqual(self.mastery(CLAIM), (0.30, 0, 0, None, 0.0, 1))
        self.assertEqual(self.mastery(COLLOCATIONS)[5], 0)
        self.assertEqual(self.mastery(ASSEMBLY)[5], 0)
        self.practice(CLAIM, "assisted", assistance="assisted", production=True)
        self.assertEqual(self.mastery(CLAIM)[5], 1)
        self.practice(CLAIM, "first-direct")
        self.assertEqual(self.mastery(CLAIM)[5], 1)
        self.practice(CLAIM, "second-direct")
        self.assertEqual(self.mastery(CLAIM), (0.8811, 2, 2, clock.stamp(NOW), 0.0, 0))
        self.practice(DISCUSSION, "downstream-again", outcome=False)
        self.assertEqual(self.mastery(ASSEMBLY), (0.6461, 1, 1, clock.stamp(NOW), 0.0, 1))
        self.assertTrue(ulm.clear_remediation(self.conn, "en", ASSEMBLY))
        self.assertFalse(ulm.clear_remediation(self.conn, "en", ASSEMBLY))
        self.assertEqual(self.mastery(ASSEMBLY), (0.6461, 1, 1, clock.stamp(NOW), 0.0, 0))

    def test_four_strand_deficits_use_active_seconds_in_language_and_window(self):
        def phase(strand, seconds, *, language="en", now=NOW):
            return ulm.record_phase(self.conn, language=language, strand=strand, activity="exercise",
                                    active_seconds=seconds, ref="lesson:1", meta={"a": 1}, now=now)

        self.assertEqual(phase("input", 1800), 1)
        phase("output", 1200, now=NOW - timedelta(days=7))
        phase("form", 600)
        phase("fluency", 0)
        phase("form", 900, now=NOW - timedelta(days=7, seconds=1))
        phase("fluency", 600, language="ja")
        phase("form", 900, now=NOW + timedelta(seconds=1))
        result = ulm.strand_balance(self.conn, "en", now=NOW)
        self.assertEqual((result["days"], result["total_minutes"], result["most_deficient"]), (7, 60.0, "fluency"))
        self.assertEqual(result["strands"], {
            "input": {"minutes": 30.0, "pct": 50.0, "target_pct": 25, "deficit_minutes": 0.0},
            "output": {"minutes": 20.0, "pct": 100 / 3, "target_pct": 25, "deficit_minutes": 0.0},
            "form": {"minutes": 10.0, "pct": 100 / 6, "target_pct": 25, "deficit_minutes": 5.0},
            "fluency": {"minutes": 0.0, "pct": 0.0, "target_pct": 25, "deficit_minutes": 15.0},
        })
        self.assertEqual(self.conn.execute("SELECT ref, meta_json FROM study_phases WHERE id = 1").fetchone(),
                         ("lesson:1", '{"a": 1}'))
        self.assertIsNone(ulm.strand_balance(self.conn, "de", now=NOW)["most_deficient"])
        with self.assertRaises(ValueError):
            phase("input", -1)

    def test_error_profile_merges_existing_listening_events_and_keeps_all_seven_buckets(self):
        schema = (ROOT / "backend/db/schema.sql").read_text(encoding="utf-8")
        study_events = schema[schema.index("CREATE TABLE IF NOT EXISTS study_events ("):].split(";", 1)[0]
        self.conn.execute(study_events)
        self.practice(VOCAB, "1", outcome=False)
        self.practice(VOCAB, "2", outcome=False, assistance="hinted")
        self.practice(VOCAB, "old", outcome=False, now=NOW - timedelta(days=15))
        self.practice(VOCAB, "3", error_bucket="lexical_gap")
        self.practice(CONNECTED, "4", outcome=False, error_bucket="task_strategy")
        self.practice("ja.f.mora_duration", "5", language="ja", outcome=False)
        items = {"items": [{"cause": "not_heard"}, {"cause": "not_heard"}, {"cause": "not_heard"},
                           {"cause": "misjudged"}, {"cause": "unknown"}]}
        store.record_event(self.conn, "listening_cause", "en", "clip", items, at=clock.stamp(NOW))
        store.record_event(self.conn, "listening_cause", "ja", "clip", items, at=clock.stamp(NOW))
        store.record_event(self.conn, "listening_cause", "en", "old", items,
                           at=clock.stamp(NOW - timedelta(days=14, seconds=1)))
        errors = ulm.error_profile(self.conn, "en", now=NOW)
        self.assertEqual(len(errors), 7)
        self.assertEqual([(item["bucket"], item["count"]) for item in errors[:4]], [
            ("phonology_decoding", 3), ("lexical_gap", 2), ("discourse_logic", 1), ("task_strategy", 1),
        ])
        self.assertEqual([item["count"] for item in errors[4:]], [0, 0, 0])
        self.assertAlmostEqual(sum(item["share"] for item in errors), 1.0)
        self.assertEqual(errors[0]["share"], 3 / 7)
        self.assertEqual(errors[0]["remedy_strand"], "form")
        self.assertTrue(errors[0]["label"] and errors[0]["remedy_hint"])

    def test_frontier_ranking_and_review_boundaries(self):
        data = authored()
        prototype = data["nodes"][0]
        specs = (
            ("due", 1, 0.0, "phonology_decoding"),
            ("covered", 1, 0.0, "phonology_decoding"),
            ("recent", 1, 0.0, "phonology_decoding"),
            ("wide", 2, 2.0, "phonology_decoding"),
            ("narrow", 2, 1.0, "lexical_gap"),
            ("priority", 1, 2.0, "lexical_gap"),
            ("far", 1, -0.1, "phonology_decoding"),
            ("b-close", 1, 0.1, "phonology_decoding"),
            ("a-close", 1, 0.1, "phonology_decoding"),
            ("a-higher-tier", 2, 0.1, "phonology_decoding"),
            ("blocked", 3, 0.0, "phonology_decoding"),
        )
        data["nodes"] = [
            {**prototype, "id": ident, "tier": tier, "anchor_b": anchor, "error_bucket": bucket,
             "tracks": ["other"] if ident in {"due", "covered", "recent"} else ["demo"]}
            for ident, tier, anchor, bucket in specs
        ]
        data["edges"] = [
            {"parent": parent, "child": child, "kind": kind, "fraction": fraction}
            for parent, child, kind, fraction in (
                ("wide", "due", "requires", 0.4),
                ("narrow", "due", "requires", 0.3),
                ("narrow", "covered", "encompasses", 0.5),
                ("a-higher-tier", "recent", "requires", 0.5),
                ("blocked", "a-close", "requires", 0.5),
                ("blocked", "b-close", "encompasses", 0.5),
            )
        ]
        data["mappings"] = {key: [] if key == "lesson_prefixes" else {} for key in data["mappings"]}
        curriculum = graph.SkillGraph.model_validate(data)
        with patch.object(graph, "load_graph", return_value=curriculum):
            self.practice("priority", "wrong", outcome=False, assistance="assisted")
            self.conn.execute(
                "INSERT INTO learner_ability (language, modality, theta, n, updated_at) VALUES ('en', ?, 0.2, 1, ?)",
                (prototype["modality"], clock.stamp(NOW)),
            )
            self.conn.executemany(
                """INSERT INTO skill_mastery (language, skill_id, mastery, last_at, implicit_credit, remediation_needed)
                   VALUES ('en', ?, ?, ?, ?, ?)""",
                [(skill, mastery, clock.stamp(NOW - timedelta(days=age)), credit, flag)
                 for skill, mastery, age, credit, flag in (
                     ("due", 0.80, 3, 0.8499, 0), ("covered", 0.95, 3, 0.85, 0), ("recent", 0.85, 2, 0, 0),
                     ("b-close", 0.20, 0, 0, 1), ("a-close", 0.25, 0, 0, 1),
                 )],
            )
            result = ulm.frontier(self.conn, "en", now=NOW)
            filtered = ulm.frontier(self.conn, "en", track="demo", now=NOW)
        self.assertEqual([node["id"] for node in result["remediation"]], ["b-close", "a-close"])
        self.assertEqual([node["id"] for node in result["due_review"]], ["due"])
        self.assertEqual([node["id"] for node in result["eligible_new"]],
                         ["wide", "narrow", "priority", "a-close", "b-close", "a-higher-tier", "far"])
        self.assertEqual([(node["id"], node["missing_prereqs"]) for node in result["locked"]],
                         [("blocked", ["a-close"])])
        self.assertEqual(filtered["due_review"], [])
        self.assertEqual(filtered["eligible_new"], result["eligible_new"])

    def test_frontier_blends_everyday_only_when_requested(self):
        self.practice(DISCUSSION, "needs-remediation", outcome=False)
        ielts = ulm.frontier(self.conn, "en", track="ielts", blend_everyday=False, now=NOW)
        blended = ulm.frontier(self.conn, "en", track="ielts", now=NOW)
        ielts_locked = {node["id"]: node for node in ielts["locked"]}
        self.assertEqual(ielts_locked[DISCUSSION]["missing_prereqs"], [ASSEMBLY, CLAIM])
        self.assertNotIn("en.t.everyday_errands", ielts_locked)
        self.assertIn("en.t.everyday_errands", {node["id"] for node in blended["locked"]})
        everyday = ulm.frontier(self.conn, "en", track="en-everyday", now=NOW)
        self.assertEqual(everyday["remediation"], [])
        self.assertIn("en.t.everyday_errands", {node["id"] for node in everyday["locked"]})

    def test_dashboard_contains_full_graph_status_and_fluency_distribution(self):
        self.practice(DISCUSSION, "flag", outcome=False)
        self.practice(COLLOCATIONS, "once")
        for skill, count in ((VOCAB, 2), (PHONOLOGY, 3)):
            for index in range(count):
                self.practice(skill, f"{skill}-{index}")
        self.conn.executemany(
            "INSERT INTO fluency_samples (at, language, mode, rate_per_min) VALUES (?, ?, ?, ?)",
            [(clock.stamp(NOW + timedelta(days=days)), language, mode, rate)
             for days, language, mode, rate in (
                 (0, "en", "read", 180), (-2, "en", "read", 160), (0, "en", "read", 210),
                 (0, "ja", "read", 300), (0, "en", "listen", 100), (1, "en", "read", 999),
             )],
        )
        result = ulm.dashboard(self.conn, "en", now=NOW)
        self.assertEqual(set(result), {"abilities", "strands", "errors", "frontier", "fluency", "nodes"})
        nodes = {node["id"]: node["status"] for node in result["nodes"]}
        self.assertEqual(len(nodes), 24)
        self.assertEqual(set(nodes.values()), {"unknown", "emerging", "proficient", "mastered", "remediation"})
        self.assertEqual(nodes[PHONOLOGY], "mastered")
        self.assertEqual(nodes[VOCAB], "proficient")
        self.assertEqual(result["abilities"]["vocab_grammar"]["n"], 3)
        self.assertEqual(result["abilities"]["speaking"]["theta"], 0.0)
        self.assertEqual(result["fluency"]["read"], {"latest_rate": 210.0, "median_rate": 180.0})
        self.assertEqual(result["fluency"]["listen"], {"latest_rate": 100.0, "median_rate": 100.0})
        self.assertEqual(result["fluency"]["write"], {"latest_rate": None, "median_rate": None})
        self.assertEqual(len(ulm.dashboard(self.conn, "ja", now=NOW)["nodes"]), 24)
        self.assertEqual(ulm.dashboard(self.conn, "de", now=NOW)["nodes"], [])


class RouterTests(unittest.TestCase):
    def setUp(self):
        uri = f"file:ulm-{uuid4().hex}?mode=memory&cache=shared"

        def connect():
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            return conn

        self.conn = self.enterContext(closing(connect()))
        self.enterContext(patch.object(routes, "get_conn", connect))
        self.enterContext(patch.object(clock, "now", return_value=NOW))
        app = FastAPI()
        app.include_router(routes.router)
        self.client = self.enterContext(TestClient(app))

    def test_every_route_rejects_cross_origin_before_opening_database(self):
        with patch.object(routes, "get_conn", side_effect=AssertionError("opened database")):
            for method, path in (
                ("GET", "/dashboard"), ("GET", "/graph"), ("GET", "/strands"), ("GET", "/errors"),
                ("POST", "/phase"), ("POST", "/remediation/clear"),
            ):
                with self.subTest(method=method, path=path):
                    response = self.client.request(method, "/ulm" + path, params={"language": "en"},
                                                   headers={"origin": "https://other.invalid"}, json={})
                    self.assertEqual(response.status_code, 403)
            response = self.client.get("/ulm/dashboard?language=en", headers={"sec-fetch-site": "cross-site"})
            self.assertEqual(response.status_code, 403)

    def test_all_endpoints_work_with_same_origin_and_persist_writes(self):
        with self.conn:
            probe(self.conn, CONNECTED, "origin-fixture", outcome=False)
        headers = {"origin": "http://testserver", "sec-fetch-site": "same-origin"}
        phase = {"language": "en", "strand": "form", "activity": "dictation", "active_seconds": 120, "ref": "clip"}
        response = self.client.post("/ulm/phase", headers=headers, json=phase)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["total_minutes"], 2.0)
        self.assertEqual(self.conn.execute("SELECT ref FROM study_phases").fetchone()[0], "clip")
        response = self.client.get("/ulm/strands?language=en&days=3", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.json()["days"], response.json()["total_minutes"]), (3, 2.0))
        errors = self.client.get("/ulm/errors?language=en&days=2", headers=headers)
        self.assertEqual(errors.status_code, 200)
        self.assertEqual((len(errors.json()), errors.json()[0]["bucket"]), (7, "phonology_decoding"))
        graph_response = self.client.get("/ulm/graph?language=en", headers=headers)
        self.assertEqual(graph_response.status_code, 200)
        graph_json = graph_response.json()
        self.assertEqual((len(graph_json["nodes"]), len(graph_json["edges"])), (24, 36))
        flagged = next(node for node in graph_json["nodes"] if node["id"] == PHONOLOGY)
        self.assertEqual(flagged["status"], "remediation")
        body = {"language": "en", "skill_id": PHONOLOGY}
        clear = self.client.post("/ulm/remediation/clear", headers=headers, json=body)
        self.assertEqual(clear.status_code, 200)
        self.assertEqual(clear.json(), {"cleared": True})
        self.assertEqual(self.client.post("/ulm/remediation/clear", headers=headers, json=body).json(),
                         {"cleared": False})
        dashboard = self.client.get("/ulm/dashboard?language=en", headers=headers)
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.json()["frontier"]["remediation"], [])
        self.assertEqual(dashboard.json()["strands"]["total_minutes"], 2.0)

    def test_invalid_phase_range_or_unknown_competency_returns_client_error(self):
        response = self.client.post("/ulm/phase", json={
            "language": "en", "strand": "input", "activity": "reading", "active_seconds": -1,
        })
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.client.get("/ulm/strands?language=en&days=0").status_code, 422)
        self.assertEqual(self.client.get("/ulm/graph?language=de").status_code, 404)
        response = self.client.post("/ulm/remediation/clear", json={"language": "en", "skill_id": "missing"})
        self.assertEqual(response.status_code, 404)


if __name__ == "__main__":
    unittest.main()
