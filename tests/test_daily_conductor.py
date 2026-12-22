"""Offline daily conductor tests using SQLite and the shipped course content."""
import json
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from app.db import SCHEMA_PATH
from app.routers import daily as daily_api, diagnostic as diagnostic_api
from app.services import clock, course, teacher_brief
from app.services.learning import daily, diagnostic, insights, profile, store


class DailyTests(unittest.TestCase):
    def setUp(self):
        self.database = f'file:{uuid4().hex}?mode=memory&cache=shared'
        self.conn = self.connect()
        self.addCleanup(self.conn.close)
        self.conn.executescript(SCHEMA_PATH.read_text('utf-8'))
        self.now = datetime(2026, 11, 13, 10)
        self.enterContext(patch.object(clock, 'now', lambda: self.now))
        self.emit = self.enterContext(patch.object(daily.hooks, 'emit_soon'))
        self.speaking = self.enterContext(patch.object(daily.coach_bridge, 'latest_lessons', return_value={}))

    def connect(self):
        conn = sqlite3.connect(self.database, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        return conn

    def activity(self, kind, language='ja', *, ref=None, days=0, data=None):
        return store.record_event(self.conn, kind, language, ref, data, at=clock.stamp(self.now - timedelta(days=days)))

    def vocab(self, language, number):
        for n in range(number):
            self.conn.execute('INSERT INTO vocab_entries (language, lemma, meaning) VALUES (?, ?, ?)',
                              (language, f'word{n}', 'meaning'))

    def completed_lesson(self, material):
        authored = course.lessons.load(material['course_id'], material['lesson_id'])
        log = json.dumps(dict(set=authored.cards[-1].sets[0].id, answers=[], sheet=None, essay=None))
        self.conn.execute('''INSERT INTO course_lessons
            (language, course_id, lesson_id, kind, log_json, started_at, updated_at, ended_at, outcome)
            VALUES (?, ?, ?, 'reading', ?, ?, ?, ?, 'finished')''',
                          (material['language'], material['course_id'], material['lesson_id'],
                           log, clock.stamp(), clock.stamp(), clock.stamp()))

    def saved_session(self, language):
        row = self.conn.execute('SELECT * FROM daily_sessions WHERE date = ? AND language = ?',
                                (clock.today(), language)).fetchone()
        return dict(row) if row else None

    def test_fresh_diagnostic_is_first_and_today_keeps_legacy_steps(self):
        for language, exam in (('en', 'toefl-2026'), ('ja', 'n1')):
            with self.subTest(language=language):
                plan = daily.compute_steps(self.conn, language)
                self.assertTrue(plan['needs_diagnostic'])
                self.assertEqual([step['id'] for step in plan['steps']], ['diagnostic', 'input', 'output'])
                current = plan['current_step']
                self.assertEqual((current['title'], current['minutes'], current['strand']), ('9 分钟水平摸底', 9, 'form'))
                self.assertEqual(current['action'], dict(type='diagnostic', language=language, course_id=exam))
                self.assertEqual(set(current), {'id', 'kind', 'title', 'subtitle', 'minutes', 'done', 'skipped',
                                                'action', 'strand', 'rationale', 'skill_id'})
                self.assertGreater(plan['ulm_summary']['total_nodes'], 0)
                report = insights.today(self.conn, language)
                self.assertEqual((report['language'], report['date']), (language, clock.today()))
                self.assertEqual([step['kind'] for step in report['steps']], ['review', 'reading', 'listening', 'output'])
                self.assertEqual(report['steps'][0], dict(kind='review', count=0, done=False, reviewed_today=0))
                self.assertEqual(report['daily'], dict(done=0, total=3, estimated_minutes=plan['total_minutes'],
                                                       all_done=False, needs_diagnostic=True, next_title=current['title']))
        self.assertIsNone(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'daily_sessions'").fetchone())

    def test_finished_diagnostic_counts_today_and_disappears_tomorrow(self):
        fresh = daily.get_or_create(self.conn, 'ja')
        self.assertEqual(fresh['current_step']['id'], 'diagnostic')
        run = diagnostic.start(self.conn, 'ja')
        placement = diagnostic.submit(self.conn, run['run_id'], [None] * len(run['items']))
        self.assertTrue(placement['weak_skills'])
        self.assertTrue(any(unit.endswith('-overview') for unit in placement['skipped_units']))
        plan = daily.get_or_create(self.conn, 'ja')
        self.assertFalse(plan['needs_diagnostic'])
        self.assertTrue(plan['steps'][0]['done'])
        self.assertEqual(plan['current_step']['id'], 'review')
        lesson = next(step for step in plan['steps'] if step['id'] == 'lesson')
        self.assertFalse(lesson['action']['lesson_id'].endswith('-overview'))
        self.assertEqual(lesson['subtitle'], '针对你的薄弱项')
        self.now += timedelta(days=1)
        self.assertNotIn('diagnostic', [step['id'] for step in daily.get_or_create(self.conn, 'ja')['steps']])

    def test_knowledge_frontier_review_and_output_budget(self):
        profile.save_profile(self.conn, 'en', {'daily_minutes': 10, 'diagnostic_completed_at': '2026-11-12 10:00:00',
                                              'weak_skills': ['listening', 'reading']})
        self.vocab('en', 12)
        plan = daily.compute_steps(self.conn, 'en')
        self.assertEqual([step['id'] for step in plan['steps']], ['review', 'lesson', 'input'])
        review, lesson, input_step = plan['steps']
        self.assertEqual((review['action']['limit'], review['minutes']), (5, 2))
        self.assertTrue(lesson['rationale'].startswith('知识前沿推进'))
        self.assertEqual(lesson['action']['course_id'], 'en-everyday')
        self.assertTrue(lesson['skill_id'])
        self.assertFalse(lesson['action']['lesson_id'].endswith('-overview'))
        self.assertEqual((lesson['action']['mode'], lesson['minutes']), ('pretest', 5))
        self.assertEqual(input_step['action'], {'type': 'reading_quick', 'language': 'en'})
        profile.save_profile(self.conn, 'en', {'daily_minutes': 20})
        plan = daily.compute_steps(self.conn, 'en')
        self.assertEqual((plan['steps'][0]['action']['limit'], plan['steps'][0]['minutes']), (10, 4))
        output = plan['steps'][-1]
        self.assertEqual((output['strand'], output['action']['type'], output['action']['words']), ('output', 'tblt', []))
        self.assertEqual(output['action']['skill_id'], output['skill_id'])
        self.assertEqual(plan['estimated_minutes'], sum(step['minutes'] for step in plan['steps']))
        self.assertEqual(plan['total_minutes'], plan['estimated_minutes'])

    def test_live_facts_update_review_listening_lesson_and_speaking(self):
        profile.save_profile(self.conn, 'ja', {'diagnostic_completed_at': '2026-11-12 10:00:00',
                                              'weak_skills': ['listening'], 'recommended_difficulty': 'challenge'})
        self.vocab('ja', 1)
        store.sync(self.conn)
        card = self.conn.execute('SELECT id FROM review_cards').fetchone()[0]
        self.activity('listening', days=1, data={'items': [{'type': 'jlpt_task', 'correct': False}] * 8})
        self.activity('reading', days=1)
        plan = daily.get_or_create(self.conn, 'ja')
        self.assertEqual(plan['steps'][2]['action'], dict(type='listening', language='ja', format='ja_task',
                                                         difficulty='challenge'))
        self.conn.execute('INSERT INTO review_log (card_id, at, rating, weak) VALUES (?, ?, 3, 1)', (card, clock.stamp()))
        self.assertFalse(daily.get_or_create(self.conn, 'ja')['steps'][0]['done'])
        self.conn.execute('INSERT INTO review_log (card_id, at, rating, weak) VALUES (?, ?, 3, 0)', (card, clock.stamp()))
        self.completed_lesson(dict(language='ja', course_id='n1', lesson_id=plan['steps'][1]['action']['lesson_id']))
        self.activity('listening')
        self.speaking.return_value = {'ja': {'id': 'speaking', 'date': clock.stamp()}}
        updated = daily.get_or_create(self.conn, 'ja')
        self.assertEqual(updated['progress'], dict(done=4, total=4, pct=100))
        self.assertIsNone(updated['current_step'])
        self.assertEqual(updated['estimated_minutes'], 0)

    def test_compute_does_not_persist_course_or_card_sync(self):
        self.vocab('ja', 1)
        self.conn.commit()
        self.conn.execute('DROP TABLE course_lessons')
        self.conn.commit()
        self.assertFalse(self.conn.in_transaction)
        plan = daily.compute_steps(self.conn, 'ja')
        self.assertIn('review', [step['id'] for step in plan['steps']])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM review_cards').fetchone()[0], 0)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'course_lessons'").fetchone())
        self.assertFalse(self.conn.in_transaction)

    def test_skip_advances_and_refresh_reselects_pinned_targets(self):
        profile.save_profile(self.conn, 'en', {'daily_minutes': 10, 'weak_skills': ['listening']})
        self.vocab('en', 12)
        initial = daily.get_or_create(self.conn, 'en')
        self.assertEqual(initial['current_step']['id'], 'diagnostic')
        skipped = daily.skip_step(self.conn, 'en', 'diagnostic')
        self.assertTrue(skipped['steps'][0]['skipped'])
        self.assertEqual(skipped['current_step']['id'], 'review')
        pinned = json.loads(self.saved_session('en')['plan_json'])['targets']
        self.assertEqual(pinned['review_target'], 5)
        self.assertEqual(pinned['input_kind'], 'listening')
        self.activity('listening', 'en')
        profile.save_profile(self.conn, 'en', {'daily_minutes': 20, 'weak_skills': ['reading']})
        self.assertEqual(daily.get_or_create(self.conn, 'en')['current_step']['action']['limit'], 5)
        before = self.saved_session('en')
        self.assertEqual(json.loads(before['plan_json'])['targets'], pinned)
        with self.assertRaisesRegex(ValueError, '没有这一步'):
            daily.skip_step(self.conn, 'en', 'missing')
        self.assertEqual(self.saved_session('en'), before)
        profile.save_profile(self.conn, 'en', {'blend_everyday': False})
        refreshed = daily.get_or_create(self.conn, 'en', force_refresh=True)
        saved = json.loads(self.saved_session('en')['plan_json'])
        self.assertEqual(saved['skipped_ids'], [])
        self.assertEqual((saved['targets']['review_target'], saved['targets']['input_kind']), (10, 'reading'))
        self.assertNotEqual(saved['targets']['lesson_id'], pinned['lesson_id'])
        self.assertEqual(refreshed['current_step']['id'], 'diagnostic')

    def test_completion_records_and_emits_once_even_if_refresh_reopens_day(self):
        daily.get_or_create(self.conn, 'ja')
        daily.skip_step(self.conn, 'ja', 'diagnostic')
        daily.skip_step(self.conn, 'ja', 'input')
        done = daily.skip_step(self.conn, 'ja', 'output')
        self.assertEqual(done['status'], 'completed')
        self.assertEqual(self.saved_session('ja')['completed_at'], clock.stamp())
        self.assertEqual(daily.get_or_create(self.conn, 'ja'), done)
        self.assertEqual(daily.get_or_create(self.conn, 'ja', force_refresh=True)['status'], 'active')
        for ident in ('diagnostic', 'input', 'output'):
            daily.skip_step(self.conn, 'ja', ident)
        self.emit.assert_called_once_with('study.daily_completed', None, dict(language='ja', steps=3))
        rows = self.conn.execute("SELECT language, ref, data_json FROM study_events WHERE kind='daily_complete'").fetchall()
        self.assertEqual([tuple(row) for row in rows], [('ja', f'daily:{clock.today()}', '{"steps": 3}')])

    def test_offline_course_passages_for_both_languages_prefer_unfinished(self):
        self.conn.execute('DROP TABLE study_documents')
        for language, course_id in (('en', 'toefl-2026'), ('ja', 'n1')):
            with self.subTest(language=language):
                passage = daily.pick_reading(self.conn, language)
                self.assertEqual(passage, daily.pick_reading(self.conn, language))
                self.assertEqual((passage['source'], passage['course_id']), ('course_passage', course_id))
                self.assertGreaterEqual(len(passage['text']), 120)
                self.assertIsNone(passage['doc_id'])
                self.completed_lesson(passage)
                self.assertNotEqual(daily.pick_reading(self.conn, language)['lesson_id'], passage['lesson_id'])
        with self.assertRaises(ValueError):
            daily.pick_reading(self.conn, 'de')

    def test_library_prefers_unread_over_recent_and_respects_language(self):
        for ident, language, opened in [('unread', 'en', 1), ('read', 'en', 2), ('ja-doc', 'ja', 3)]:
            doc = {'id': ident, 'lang': language, 'openedAt': opened, 'title': ident, 'text': f'Passage {ident}.',
                   'url': f'https://example.test/{ident}'}
            self.conn.execute('INSERT INTO study_documents VALUES (?, ?, NULL, 1)', (ident, json.dumps(doc)))
        self.conn.execute("INSERT INTO reading_exercises VALUES ('exercise', 'en', 'read', 'https://example.test/read', '{}')")
        self.activity('reading', 'en', ref='exercise')
        self.assertEqual(daily.pick_reading(self.conn, 'en'), dict(source='library', language='en', title='unread',
                                                                 text='Passage unread.', course_id=None,
                                                                 lesson_id=None, doc_id='unread'))
        self.assertEqual(daily.pick_reading(self.conn, 'ja')['doc_id'], 'ja-doc')
        self.activity('reading', 'en', ref='unread')
        self.assertEqual(daily.pick_reading(self.conn, 'en')['doc_id'], 'read')
        pdf = json.dumps(dict(id='pdf', lang='de', title='PDF', text=''))
        self.conn.execute('INSERT INTO study_documents VALUES (?, ?, ?, 1)', ('pdf', pdf, b'%PDF-1.7'))
        self.assertEqual(daily.pick_reading(self.conn, 'de'), dict(source='library', language='de', title='PDF',
                                                                 text='', course_id=None, lesson_id=None, doc_id='pdf'))

    def test_teacher_brief_recomputes_using_skips_and_pinned_input(self):
        daily.get_or_create(self.conn, 'ja')
        daily.skip_step(self.conn, 'ja', 'diagnostic')
        self.assertEqual(teacher_brief.snapshot(self.conn, 'ja')['next_step']['kind'], 'reading')
        stale = self.saved_session('ja')['plan_json']
        self.activity('reading')
        live = daily.compute_steps(self.conn, 'ja', skipped_ids={'diagnostic'}, saved_targets={'input_kind': 'reading'})
        snap = teacher_brief.snapshot(self.conn, 'ja')
        self.assertEqual((snap['today_done_count'], snap['today_total_count']),
                         (live['progress']['done'], live['progress']['total']))
        self.assertEqual(snap['next_step']['title'], live['current_step']['title'])
        self.assertEqual(snap['next_move']['move'], 'daily_step')
        self.assertEqual(self.saved_session('ja')['plan_json'], stale)
        self.speaking.return_value = {'ja': {'id': 'speaking', 'date': clock.stamp()}}
        self.assertEqual(teacher_brief.snapshot(self.conn, 'ja')['next_move']['move'], 'celebrate_done')

    def test_mounted_routes_accept_same_origin_and_reject_cross_origin(self):
        from app.main import app

        self.enterContext(patch.object(daily_api, 'get_conn', self.connect))
        self.enterContext(patch.object(diagnostic_api, 'get_conn', self.connect))
        client = TestClient(app, base_url='http://localhost')
        self.addCleanup(client.close)
        foreign = {'origin': 'https://example.test'}
        local = {'origin': 'http://localhost'}
        routes = (
            ('GET', '/daily/session?language=ja', None, 200),
            ('POST', '/daily/session/skip', {'language': 'ja', 'step_id': 'diagnostic'}, 200),
            ('POST', '/daily/session/refresh', {'language': 'ja'}, 200),
            ('POST', '/daily/pick-reading', {'language': 'ja'}, 200),
            ('GET', '/teacher/profile?language=ja', None, 200),
            ('PUT', '/teacher/profile', {'language': 'ja', 'daily_minutes': 10}, 200),
            ('GET', '/teacher/supervision', None, 200),
            ('PUT', '/teacher/supervision', {'mode': 'gentle'}, 200),
            ('GET', '/diagnostic/latest?language=ja', None, 200),
            ('POST', '/diagnostic/start', {'language': 'ja'}, 201),
            ('POST', '/diagnostic/submit', {'run_id': 999, 'answers': []}, 404),
        )
        for method, path, body, expected in routes:
            with self.subTest(method=method, path=path):
                self.assertEqual(client.request(method, '/api' + path, headers=foreign, json=body).status_code, 403)
                response = client.request(method, '/api' + path, headers=local, json=body)
                self.assertEqual(response.status_code, expected, response.text)
        bad_skip = client.post('/api/daily/session/skip', json={'language': 'ja', 'step_id': 'missing'})
        self.assertEqual((bad_skip.status_code, bad_skip.json()['detail']), (422, '没有这一步'))
        self.assertEqual(client.post('/api/daily/pick-reading', json={'language': 'de'}).status_code, 404)


if __name__ == '__main__':
    unittest.main()
