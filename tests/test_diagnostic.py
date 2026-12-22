"""Offline tests for teacher preferences and legacy diagnostic compatibility."""
import json
import random
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from app.db import SCHEMA_PATH
from app.routers import diagnostic as diagnostic_api
from app.services import course, listening_preferences
from app.services.course import lessons
from app.services.learning import diagnostic, profile


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.database = f'file:{uuid4().hex}?mode=memory&cache=shared'
        self.conn = self.connect()
        self.addCleanup(self.conn.close)
        self.conn.executescript(SCHEMA_PATH.read_text('utf-8'))
        hook = patch.object(diagnostic.hooks, 'emit_soon')
        self.emit = hook.start()
        self.addCleanup(hook.stop)

    def connect(self):
        conn = sqlite3.connect(self.database, uri=True)
        conn.row_factory = sqlite3.Row
        return conn

    def payload(self, run_id):
        row = self.conn.execute('SELECT payload_json FROM diagnostic_runs WHERE id = ?', (run_id,)).fetchone()
        return json.loads(row[0])

    def answers_for(self, run_id):
        answers = []
        for item in self.payload(run_id)['items']:
            if item['question_type'] == 'choice':
                answers.append(item['answer'])
            elif item['question_type'] == 'blank':
                answers.append(item['accept'][0])
            else:
                answers.append(item['chunks'])
        return answers


class ProfileTests(DatabaseTest):
    def test_defaults_and_preset_inference(self):
        for language, goal in [('en', 'toefl-2026'), ('ja', 'n1'), ('fr', 'general')]:
            with self.subTest(language=language):
                self.assertEqual(profile.get_profile(self.conn, language), {
                    'language': language, 'configured': False, 'goal_exam': goal, 'target_score': '',
                    'daily_minutes': 20, 'self_level': 'intermediate', 'skip_overviews': True,
                    'blend_everyday': True,
                    'diagnostic_completed_at': None, 'weak_skills': [], 'skipped_units': [],
                    'recommended_difficulty': 'intermediate',
                })
        course.save_language_settings(self.conn, 'en', course.Teaching(mode='off', preset='ielts'))
        self.assertEqual(profile.get_profile(self.conn, 'en')['goal_exam'], 'ielts')
        self.conn.execute('UPDATE settings SET value = ? WHERE key = ?',
                          ('{"mode":"ambient","preset":"n1"}', 'teaching_language:en'))
        self.assertEqual(profile.get_profile(self.conn, 'en')['goal_exam'], 'toefl-2026')

    def test_partial_updates_sync_flags_and_persistence(self):
        with self.conn:
            listening_preferences.save(self.conn, 'en', listening_preferences.Plan(
                format='en_conversation', topic='campus'))
            profile.save_profile(self.conn, 'en', {'goal_exam': 'ielts', 'target_score': '7.5',
                                                   'recommended_difficulty': 'challenge'}, sync_course=False)
            self.assertIsNone(course.language_settings(self.conn, 'en').preset)
            self.assertEqual(listening_preferences.read(self.conn, 'en').difficulty, 'default')
            saved = profile.save_profile(self.conn, 'en', {'daily_minutes': 35}, sync_listening=True)
        with closing(self.connect()) as conn:
            self.assertEqual(profile.get_profile(conn, 'en'), saved)
            self.assertTrue(saved['configured'])
            self.assertEqual((saved['goal_exam'], saved['target_score'], saved['daily_minutes']), ('ielts', '7.5', 35))
            self.assertEqual(course.language_settings(conn, 'en'), course.Teaching(mode='ambient', preset='ielts'))
            self.assertEqual(listening_preferences.read(conn, 'en').model_dump(),
                             {'format': 'en_conversation', 'topic': 'campus', 'difficulty': 'challenge'})
            raw = conn.execute("SELECT value FROM settings WHERE key = 'learner_profile:en'").fetchone()[0]
            self.assertEqual(json.loads(raw), {key: value for key, value in saved.items()
                                              if key not in ('language', 'configured')})
            profile.save_profile(conn, 'en', {'goal_exam': 'n1'})
            self.assertEqual(course.language_settings(conn, 'en').preset, 'ielts')

        french = course.presets()['ielts'].model_copy(update={'language': 'fr'})
        with patch.object(course, 'presets', return_value={'ielts': french}):
            self.assertTrue(profile.save_profile(self.conn, 'fr', {'goal_exam': 'ielts'})['configured'])
        self.assertIsNone(course.language_settings(self.conn, 'fr').preset)

    def test_strict_profile_validation(self):
        invalid = {'goal_exam': 'x' * 49, 'target_score': 'x' * 41, 'daily_minutes': '20',
                   'self_level': 'expert', 'skip_overviews': 1, 'diagnostic_completed_at': 1,
                   'weak_skills': ['reading'] * 21, 'skipped_units': ['lesson'] * 201,
                   'recommended_difficulty': 'default', 'extra': True}
        for key, value in invalid.items():
            with self.subTest(key=key), self.assertRaises(ValidationError):
                profile.save_profile(self.conn, 'en', {key: value})
        for value in (4, 121, True):
            with self.subTest(daily_minutes=value), self.assertRaises(ValidationError):
                profile.save_profile(self.conn, 'en', {'daily_minutes': value})
        self.assertFalse(profile.get_profile(self.conn, 'en')['configured'])

    def test_supervision_defaults_updates_and_validation(self):
        self.assertEqual(profile.get_supervision(self.conn), {'mode': 'ame', 'start_on_today': False})
        self.assertEqual(profile.save_supervision(self.conn, mode='gentle'), {'mode': 'gentle', 'start_on_today': False})
        self.assertEqual(profile.save_supervision(self.conn, start_on_today=True),
                         {'mode': 'gentle', 'start_on_today': True})
        with self.assertRaises(ValueError):
            profile.save_supervision(self.conn, mode='off', start_on_today='0')
        with self.assertRaises(ValueError):
            profile.save_supervision(self.conn, mode='invalid', start_on_today=False)
        self.assertEqual(profile.get_supervision(self.conn), {'mode': 'gentle', 'start_on_today': True})
        profile.save_supervision(self.conn, mode='off', start_on_today=False)
        rows = self.conn.execute("SELECT key, value FROM settings WHERE key LIKE 'teacher_%'").fetchall()
        self.assertEqual(dict(map(tuple, rows)), {'teacher_supervision_mode': 'off', 'teacher_start_on_today': '0'})


class DiagnosticTests(DatabaseTest):
    def test_in_flight_run_from_previous_version_can_still_submit(self):
        run_id = diagnostic.start(self.conn, 'en', max_items=4)['run_id']
        payload = self.payload(run_id)
        previous_format = {key: payload[key] for key in ('items', 'overview_units')}
        self.conn.execute('UPDATE diagnostic_runs SET payload_json = ? WHERE id = ?',
                          (json.dumps(previous_format), run_id))
        result = diagnostic.submit(self.conn, run_id, self.answers_for(run_id))
        self.assertEqual((result['score'], result['total']), (4, 4))
        self.assertEqual(diagnostic.latest(self.conn, 'en'), result)

    def test_authored_runs_are_deterministic_and_stratified(self):
        for language, course_id, sections in [
            ('en', 'toefl-2026', ['writing', 'reading', 'listening', 'speaking']),
            ('en', 'ielts', ['listening', 'reading', 'writing']),
            ('ja', 'n1', ['vocab', 'grammar', 'reading', 'listening']),
        ]:
            with self.subTest(course=course_id):
                run = diagnostic.start(self.conn, language, course_id)
                repeat = diagnostic.start(self.conn, language, course_id)
                self.assertNotEqual(run['run_id'], repeat['run_id'])
                self.assertEqual(run['items'], repeat['items'])
                self.assertEqual(len(run['items']), 10)
                section_ids = [item['section_id'] for item in run['items']]
                self.assertEqual(section_ids[:2 * len(sections)], sections * 2)
                holders = lessons.holders(course.presets()[course_id])
                for item in run['items']:
                    self.assertFalse({'answer', 'accept', 'chunks', 'extra', 'why', 'notes', 'audio'} & item.keys())
                    self.assertFalse(item['lesson_id'].endswith('-overview'))
                    self.assertNotIn(item['lesson_id'], holders)
                    self.assertLessEqual(len(item.get('text', '')), 900)
                    if item['question_type'] == 'order':
                        self.assertGreaterEqual(len(item['pool']), item['slots'])
                audio = diagnostic.start(self.conn, language, course_id, include_audio=True)
                self.assertTrue(any(item.get('audio') for item in audio['items']))
        self.assertIsNone(diagnostic.latest(self.conn, 'en'))

    def test_resolution_and_item_limit(self):
        self.assertEqual(diagnostic.start(self.conn, 'en', max_items=0)['course_id'], 'toefl-2026')
        self.assertEqual(len(diagnostic.start(self.conn, 'ja', max_items=-1)['items']), 4)
        course.save_language_settings(self.conn, 'en', course.Teaching(mode='ambient', preset='ielts'))
        self.assertEqual(diagnostic.start(self.conn, 'en')['course_id'], 'ielts')
        profile.save_profile(self.conn, 'en', {'goal_exam': 'toefl-2026'}, sync_course=False)
        self.assertEqual(diagnostic.start(self.conn, 'en')['course_id'], 'toefl-2026')
        explicit = diagnostic.start(self.conn, 'en', 'ielts', max_items=99)
        self.assertEqual(explicit['course_id'], 'ielts')
        self.assertEqual(len(explicit['items']), 12)
        profile.save_profile(self.conn, 'en', {'goal_exam': 'general'})
        self.assertEqual(diagnostic.start(self.conn, 'en')['course_id'], 'ielts')
        with self.assertRaisesRegex(ValueError, '这门语言还没有可用的诊断课程'):
            diagnostic.start(self.conn, 'de', 'n1')

    def test_scoring_difficulty_and_order_pool(self):
        for count, difficulty in [(0, 'foundation'), (4, 'foundation'), (5, 'intermediate'),
                                  (7, 'intermediate'), (8, 'challenge'), (10, 'challenge')]:
            with self.subTest(score=count):
                run = diagnostic.start(self.conn, 'en')
                run_id = run['run_id']
                stored = self.payload(run_id)['items'][0]
                self.assertEqual(stored['question_type'], 'order')
                pool = stored['chunks'] + stored.get('extra', [])
                random.Random(f"diag:toefl-2026:{stored['lesson_id']}:0").shuffle(pool)
                self.assertEqual((run['items'][0]['pool'], run['items'][0]['slots']), (pool, len(stored['chunks'])))
                answers = self.answers_for(run_id)[:count] + [None] * (10 - count)
                result = diagnostic.submit(self.conn, run_id, answers)
                self.assertEqual((result['score'], result['total'], result['accuracy']), (count, 10, count / 10))
                self.assertEqual(result['recommended_difficulty'], difficulty)
                self.assertEqual(result['items_review'][0]['expected'], stored['chunks'])
                if count == 5:
                    self.assertEqual(result['weak_skills'], ['reading', 'listening', 'speaking', 'writing'])
                self.assertIsNone(self.conn.execute('SELECT id FROM course_mistakes WHERE id = ?',
                                                   (f'diag:{run_id}:0',)).fetchone())
        self.assertEqual(diagnostic.latest(self.conn, 'en'), result)
        self.assertIsNone(diagnostic.latest(self.conn, 'ja'))

    def test_submission_records_mistakes_profile_course_event_and_hook(self):
        profile.save_profile(self.conn, 'en', {'daily_minutes': 35, 'skip_overviews': False}, sync_listening=False)
        listening_preferences.save(self.conn, 'en', listening_preferences.Plan(format='en_talk', topic='science'))
        run = diagnostic.start(self.conn, 'en', 'ielts')
        run_id = run['run_id']
        items = self.payload(run_id)['items']
        answers = self.answers_for(run_id)
        blank = next(i for i, item in enumerate(items) if item['question_type'] == 'blank')
        self.assertIn('___', run['items'][blank]['fill'])
        self.assertNotIn('{' + answers[blank] + '}', run['items'][blank]['fill'])
        answers[0] = bool(answers[0]) if answers[0] in (0, 1) else float(answers[0])
        answers[blank] = 'wrong'
        self.emit.side_effect = ValueError('event not registered')
        result = diagnostic.submit(self.conn, run_id, answers)
        self.assertEqual((result['accuracy'], result['score']), (0.8, 8))
        self.assertEqual(result['weak_skills'], ['reading'])
        self.assertEqual([(s['id'], s['accuracy'], s['status']) for s in result['sections']],
                         [('listening', 0.75, 'ok'), ('reading', 0.667, 'weak'), ('writing', 1.0, 'strong')])
        self.assertIn('writing-line-method', result['skipped_units'])
        self.assertNotIn('listening-p1-method', result['skipped_units'])
        self.assertNotIn('listening-mock', result['skipped_units'])
        self.assertFalse(any(unit.endswith('-overview') for unit in result['skipped_units']))

        misses = self.conn.execute('SELECT * FROM course_mistakes WHERE run_id = ? ORDER BY id', (run_id,)).fetchall()
        self.assertEqual([row['id'] for row in misses], [f'diag:{run_id}:0', f'diag:{run_id}:{blank}'])
        for row, index in zip(misses, (0, blank)):
            item = items[index]
            self.assertEqual((row['kind'], row['language'], row['course_id'], row['lesson_id'], row['point_id']),
                             ('course_q', 'en', 'ielts', item['lesson_id'], item['point_id']))
            self.assertEqual(json.loads(row['payload_json'])['question_type'], item['question_type'])
            self.assertFalse(result['items_review'][index]['correct'])
        event = self.conn.execute("SELECT * FROM study_events WHERE kind = 'diagnostic'").fetchone()
        self.assertEqual((event['language'], event['ref'], event['at']), ('en', f'diag:{run_id}', result['finished_at']))
        self.assertEqual(json.loads(event['data_json']), {
            'course_id': 'ielts', 'score': 8, 'total': 10, 'accuracy': 0.8, 'weak_skills': ['reading'],
            'recommended_difficulty': 'challenge',
        })
        saved = profile.get_profile(self.conn, 'en')
        for key in ('weak_skills', 'skipped_units', 'recommended_difficulty'):
            self.assertEqual(saved[key], result[key])
        self.assertEqual((saved['daily_minutes'], saved['goal_exam'], saved['diagnostic_completed_at']),
                         (35, 'ielts', result['finished_at']))
        self.assertEqual(course.language_settings(self.conn, 'en').preset, 'ielts')
        self.assertEqual(listening_preferences.read(self.conn, 'en').model_dump(),
                         {'format': 'en_talk', 'topic': 'science', 'difficulty': 'challenge'})
        row = self.conn.execute('SELECT answers_json, result_json FROM diagnostic_runs WHERE id = ?',
                                (run_id,)).fetchone()
        self.assertEqual((json.loads(row[0]), json.loads(row[1])), (answers, result))
        self.assertEqual(diagnostic.latest(self.conn, 'en'), result)
        self.emit.assert_called_once_with('study.diagnostic_completed', None, {'language': 'en', 'accuracy': 80})

    def test_lesson_rotation_folding_and_skip_thresholds(self):
        outline = lessons.Course.model_validate({
            'version': 3, 'id': 'fixture', 'language': 'en', 'title': 'Fixture', 'sections': [{
                'id': 'reading', 'title': 'Reading', 'venue': 'reading',
                'lessons': ['reading-overview', 'unlisted-overview', 'lesson-a', 'lesson-b', 'solo',
                            'method', 'practice'],
                'parts': [{'title': 'Overview', 'lessons': ['reading-overview']},
                          {'title': 'Pair', 'lessons': ['lesson-a', 'lesson-b'],
                           'practice': {'title': 'Practice', 'lesson': 'practice', 'brief': []}},
                          {'title': 'Solo', 'lessons': ['solo']},
                          {'title': 'Holder', 'lessons': ['method', 'practice']}],
            }],
        })
        blank = {'stem': 'Fill in the blank', 'accept': ['first option', 'TWO WORDS'], 'why': 'Reason', 'point': 'p'}
        quiz = lessons.Quiz.model_validate({
            'id': 'quiz', 'title': 'Quiz', 'type': 'quiz', 'minutes': 6, 'pass': 0.8, 'points': ['p'],
            'sets': [{'id': 'one', 'groups': [{'text': 'x' * 901, 'items': [blank]}, {'items': [blank, blank]}]},
                     {'id': 'two', 'groups': [{'items': [{**blank, 'stem': 'Second set'}]}]}],
        })
        presets = {outline.id: outline}
        with patch.object(course, 'presets', return_value=presets), \
                patch.object(course.content, 'presets', return_value=presets), \
                patch.object(lessons, 'load', side_effect=lambda _, ident: None if ident == 'method'
                             else SimpleNamespace(cards=[quiz])):
            run = diagnostic.start(self.conn, 'en', outline.id, max_items=4)
            self.assertEqual([item['lesson_id'] for item in run['items']], ['lesson-a', 'solo', 'lesson-b', 'solo'])
            self.assertTrue(all(item['stem'] == blank['stem'] for item in run['items']))
            result = diagnostic.submit(self.conn, run['run_id'],
                                       ['   two \t words ', 'wrong', 'FIRST OPTION', 'first option'])
        self.assertEqual(result['accuracy'], 0.75)
        self.assertEqual(result['sections'][0]['status'], 'ok')
        self.assertEqual(result['weak_skills'], ['reading'])
        self.assertEqual(result['skipped_units'], ['reading-overview', 'unlisted-overview', 'lesson-a'])

    def test_submit_failure_is_retryable(self):
        run_id = diagnostic.start(self.conn, 'en', max_items=4)['run_id']
        with patch.object(profile, 'save_profile', side_effect=RuntimeError('write failed')):
            with self.assertRaisesRegex(RuntimeError, 'write failed'):
                diagnostic.submit(self.conn, run_id, [None] * 4)
        self.assertIsNone(diagnostic.latest(self.conn, 'en'))
        for table in ('study_events', 'course_mistakes'):
            self.assertEqual(self.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        row = self.conn.execute('SELECT answers_json, finished_at FROM diagnostic_runs WHERE id = ?',
                                (run_id,)).fetchone()
        self.assertEqual(tuple(row), (None, None))
        self.emit.assert_not_called()
        self.assertEqual(diagnostic.submit(self.conn, run_id, self.answers_for(run_id))['score'], 4)

    def test_latest_uses_completion_order_within_a_second(self):
        first, second, _ = [diagnostic.start(self.conn, 'en', max_items=4)['run_id'] for _ in range(3)]
        instant = datetime(2026, 11, 13, 10)
        with patch.object(diagnostic.clock, 'now', side_effect=[instant, instant.replace(microsecond=1)]):
            diagnostic.submit(self.conn, second, [None] * 4)
            completed_last = diagnostic.submit(self.conn, first, self.answers_for(first))
        self.assertEqual(diagnostic.latest(self.conn, 'en'), completed_last)


class DiagnosticAPITests(DatabaseTest):
    def setUp(self):
        super().setUp()
        guard = patch.object(diagnostic_api, 'get_conn', self.connect)
        guard.start()
        self.addCleanup(guard.stop)
        app = FastAPI()
        app.include_router(diagnostic_api.router, prefix='/api')
        self.client = self.enterContext(TestClient(app))

    def test_origin_dependency_applies_to_every_route(self):
        for method, path in [('GET', 'teacher/profile?language=en'), ('PUT', 'teacher/profile'),
                             ('GET', 'teacher/supervision'), ('PUT', 'teacher/supervision'),
                             ('GET', 'diagnostic/latest?language=en'), ('POST', 'diagnostic/start'),
                             ('POST', 'diagnostic/submit'), ('GET', 'diagnostic/1/audio/0')]:
            with self.subTest(method=method, path=path):
                response = self.client.request(method, '/api/' + path, headers={'Origin': 'https://other.example'})
                self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get('/api/teacher/profile?language=en',
                                         headers={'Sec-Fetch-Site': 'cross-site'}).status_code, 403)
        self.assertEqual(self.client.get('/api/teacher/profile?language=en',
                                         headers={'Origin': 'http://testserver'}).status_code, 200)

    def test_profile_and_supervision_routes(self):
        updated = self.client.put('/api/teacher/profile', json={'language': 'EN', 'daily_minutes': 40})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json(), self.client.get('/api/teacher/profile?language=en').json())
        self.assertEqual(updated.json()['daily_minutes'], 40)
        everyday = self.client.put('/api/teacher/profile', json={
            'language': 'ja', 'goal_exam': 'ja-everyday', 'blend_everyday': False,
        })
        self.assertEqual(everyday.status_code, 200)
        self.assertEqual(everyday.json()['goal_exam'], 'ja-everyday')
        self.assertFalse(everyday.json()['blend_everyday'])
        self.assertFalse(self.client.put('/api/teacher/profile', json={
            'language': 'ja', 'blend_everyday': None,
        }).json()['blend_everyday'])
        for data in ({'daily_minutes': '40'}, {'daily_minutes': None}, {'diagnostic_completed_at': 'now'}):
            self.assertEqual(self.client.put('/api/teacher/profile', json={'language': 'en', **data}).status_code, 422)
        self.assertEqual(self.client.put('/api/teacher/supervision',
                                         json={'mode': 'gentle', 'start_on_today': True}).json(),
                         {'mode': 'gentle', 'start_on_today': True})
        self.assertEqual(self.client.get('/api/teacher/supervision').json(),
                         {'mode': 'gentle', 'start_on_today': True})
        self.assertEqual(self.client.put('/api/teacher/supervision', json={'mode': 'invalid'}).status_code, 422)

    def test_diagnostic_routes_and_submission_errors(self):
        latest = '/api/diagnostic/latest?language=ja'
        submit = '/api/diagnostic/submit'
        self.assertEqual(self.client.get(latest).json(), {'latest': None})
        self.assertEqual(self.client.post(submit, json={'run_id': 1, 'answers': []}).status_code, 404)
        self.assertEqual(self.client.post('/api/diagnostic/start', json={'language': 'de'}).status_code, 422)
        start = self.client.post('/api/diagnostic/start', json={'language': 'ja', 'include_audio': True})
        self.assertEqual(start.status_code, 201)
        run = start.json()
        self.assertEqual(run['course_id'], 'n1')
        self.assertEqual(self.client.get(latest).json(), {'latest': None})
        self.assertEqual(self.client.post(submit, json={'run_id': run['run_id'], 'answers': []}).status_code, 422)
        body = {'run_id': run['run_id'], 'answers': self.answers_for(run['run_id'])}
        result = self.client.post(submit, json=body)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['accuracy'], 1.0)
        self.assertEqual(self.client.get(latest).json(), {'latest': result.json()})
        self.assertEqual(self.client.post(submit, json=body).status_code, 409)
        self.emit.assert_called_once()


if __name__ == '__main__':
    unittest.main()
