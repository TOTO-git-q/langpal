"""Offline integration tests for daily planning, ULM evidence, and Ame's task turns."""
import json
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests.test_diagnostic import DatabaseTest
from tests import test_lore as chat_fixture

from app.main import app
from app.routers import daily as daily_api, diagnostic as diagnostic_api, fluency as fluency_api
from app.routers import listening, reading, review, tblt as tblt_api, teaching, ulm as ulm_api
from app.services import clock, course, listening_formats, listening_sessions, teacher_brief
from app.services.learning import daily, graph, profile, store, tblt, ulm


class IntegrationTests(DatabaseTest):
    def setUp(self):
        super().setUp()
        modules = (daily_api, diagnostic_api, fluency_api, listening, listening_sessions,
                   reading, reading.reading_errors, review, tblt_api, teaching, ulm_api)
        for module in modules:
            self.enterContext(patch.object(module, 'get_conn', self.connect))
        self.enterContext(patch.object(course.lesson, 'warm'))
        self.enterContext(patch.object(course.generate, 'top_up'))
        self.clock_now = self.enterContext(patch.object(clock, 'now', return_value=clock.now().replace(microsecond=0)))
        self.client = TestClient(app, base_url='http://localhost')
        self.addCleanup(self.client.close)

    def post(self, path, body, status=200):
        response = self.client.post('/api' + path, json=body)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def steps(self):
        plan = daily.compute_steps(self.conn, 'en')
        return {step['id']: step for step in plan['steps']}

    def test_diagnostic_remediation_fire_and_fluency_drive_the_plan(self):
        fresh = self.steps()
        self.assertEqual(fresh['diagnostic']['minutes'], 9)
        self.assertEqual(fresh['output']['action']['type'], 'tblt')
        run = self.post('/diagnostic/start', {'language': 'en'}, 201)
        payload = self.payload(run['run_id'])
        item = payload['blocks']['listen_split'][0]
        self.post('/diagnostic/submit', {
            'run_id': run['run_id'],
            'answers': {'elapsed_seconds': 420, 'listen_split': [
                {'audio': (item['answer'] + 1) % 3, 'written': item['meaning_answer']},
            ]},
        })
        self.clock_now.return_value += timedelta(seconds=1)
        plan = daily.compute_steps(self.conn, 'en')
        self.assertTrue(plan['steps'][0]['done'])
        self.assertEqual(plan['ulm_summary']['top_error']['bucket'], 'phonology_decoding')
        self.assertLess(plan['ulm_summary']['abilities']['listening']['theta'], 0)
        node = next(row for row in ulm.dashboard(self.conn, 'en')['nodes'] if row['id'] == 'en.f.phonology_stress')
        self.assertLess(node['mastery'], node['bkt']['L0'])
        self.assertEqual(node['opportunities'], 1)
        self.assertEqual(self.steps()['input']['kind'], 'listening')

        ulm.record_opportunity(self.conn, opp_id='register-miss', language='en', skill_id='en.d.register_tone',
                               source='test', outcome=False)
        lesson = self.steps()['lesson']
        self.assertEqual((lesson['skill_id'], lesson['action']['course_id']),
                         ('en.f.daily_speech_acts', 'en-everyday'))
        self.assertTrue(lesson['rationale'].startswith('地基回溯补强'))
        if 'review' in self.steps():
            daily.skip_step(self.conn, 'en', 'review')
        self.assertIn(lesson['rationale'], teacher_brief.prompt_block(self.conn, 'en'))
        self.conn.commit()
        started = self.post('/teaching/lesson/start', {key: lesson['action'][key]
                            for key in ('language', 'lesson_id', 'mode')}, 201)['lesson']
        self.assertEqual(started['lesson_id'], lesson['action']['lesson_id'])
        self.post('/teaching/lesson/stop', {'run_id': started['id']})

        profile.save_profile(self.conn, 'en', {'blend_everyday': False})
        self.assertNotEqual(self.steps()['lesson']['action']['course_id'], 'en-everyday')
        profile.save_profile(self.conn, 'en', {'blend_everyday': True})
        ulm.clear_remediation(self.conn, 'en', 'en.f.daily_speech_acts')
        skill = 'en.f.articles_det'
        earlier = clock.now() - timedelta(days=5)
        for index in range(3):
            ulm.record_opportunity(self.conn, opp_id=f'article-{index}', language='en', skill_id=skill,
                                   source='test', outcome=True, now=earlier)
        ulm.record_opportunity(self.conn, opp_id='assembly', language='en', skill_id='en.d.sentence_assembly',
                               source='test', outcome=True)
        credit = self.conn.execute('SELECT implicit_credit FROM skill_mastery WHERE skill_id=?', (skill,)).fetchone()[0]
        self.assertGreater(credit, 0)
        due = self.steps()['lesson']
        self.assertEqual((due['skill_id'], due['rationale']), (skill, '间隔复查与隐式信用巩固'))
        output = self.steps()['output']
        self.assertEqual(output['action']['skill_id'], skill)

        store.record_event(self.conn, 'reading', 'en', 'daily-input')
        ulm.record_phase(self.conn, language='en', strand='input', activity='reading',
                         active_seconds=240, ref='daily-input')
        self.assertEqual(self.steps()['fluency']['action']['mode'], 'speed_read')
        self.conn.commit()
        material = self.post('/fluency/speed-read/start', {'language': 'en'})
        self.post('/fluency/speed-read/submit', {
            'passage_id': material['passage_id'], 'active_seconds': 45, 'answers': [0, 1],
        })
        current = daily.compute_steps(self.conn, 'en', saved_targets={'fluency_mode': 'speed_read'})
        self.assertTrue(next(step for step in current['steps'] if step['id'] == 'fluency')['done'])
        profile.save_profile(self.conn, 'en', {'daily_minutes': 25})
        next_day = daily.compute_steps(self.conn, 'en', clock.now() + timedelta(days=1))
        steps = {step['id']: step for step in next_day['steps']}
        self.assertLessEqual(len(steps), 5)
        self.assertIn('input', steps)
        self.assertEqual(steps['fluency']['action']['mode'], 'narrow_listen')

        self.conn.commit()
        task = self.post('/tblt/start', {'language': 'en', 'template_id': output['action']['template_id']}, 201)
        turn = {'run_id': task['id'], 'text': 'I found an umbrella. The umbrella is at the front desk.'}
        self.assertEqual(self.post('/tblt/turn', turn)['outcome'], 'independent_pass')
        self.post('/tblt/turn', turn, 409)
        self.assertTrue(self.steps()['output']['done'])
        evidence = self.conn.execute('SELECT outcome, assistance FROM skill_opportunities WHERE id = ?',
                                     (f'tblt:{task["id"]}',)).fetchall()
        self.assertEqual([tuple(row) for row in evidence], [(1, 'independent')])

    def test_reading_and_listening_grades_record_first_evidence_only(self):
        ident = 'r2-' + 'a' * 64
        items = [{'skill': 'vocabulary', 'options': ['A', 'B', 'C'], 'answer': 0},
                 {'skill': 'detail', 'options': ['A', 'B', 'C'], 'answer': 1}]
        self.conn.execute('INSERT INTO reading_exercises VALUES (?, ?, ?, ?, ?)',
                          (ident, 'en', 'A notice', '', json.dumps({'words': 100, 'items': items})))
        for index in range(9):
            store.record_event(self.conn, 'lookup', 'en', ident, {'lemma': f'word{index}'})
        self.conn.commit()
        self.post(f'/reader/exercises/{ident}/submit', {'choices': [1, 1]})
        self.post(f'/reader/exercises/{ident}/submit', {'choices': [0, 0]})

        exercise = listening_formats.Exercise.model_validate({
            'title': 'A station announcement',
            'script': [{'speaker': 'A', 'text': 'The train leaves at noon.'}],
            'questions': [{'prompt': 'When does it leave?', 'choices': ['Noon', 'Morning', 'Night'],
                           'answer': 0, 'evidence': [1], 'explanation': 'It leaves at noon.', 'skill': 'detail'}],
        })
        fmt = listening_formats.FORMATS['en_announcement']
        listening_sessions.create('its-listen', exercise, fmt, b'fake audio', [], {'title': exercise.title})
        for _ in range(2):
            self.post('/listening/practice/its-listen/play', {}, 201)
        path = '/listening/practice/its-listen/grade'
        receipt = self.post(path, {'selections': [0]})
        self.assertEqual(self.post(path, {'selections': [1]}), receipt)

        phases = self.conn.execute('SELECT activity, strand, active_seconds FROM study_phases ORDER BY id').fetchall()
        self.assertEqual([tuple(row) for row in phases], [('reading', 'form', 60), ('listening', 'form', 120)])
        rows = self.conn.execute('SELECT id, assistance, outcome, error_bucket FROM skill_opportunities ORDER BY id')
        self.assertEqual([tuple(row) for row in rows], [
            ('listening:its-listen:0', 'replayed', 1, ''),
            (f'reading:{ident}:0', 'assisted', 0, 'lexical_gap'),
            (f'reading:{ident}:1', 'assisted', 1, ''),
        ])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM learner_ability').fetchone()[0], 0)

    def test_lesson_quiz_writing_and_review_use_distinct_idempotent_evidence(self):
        profile.save_profile(self.conn, 'en', {})
        self.conn.commit()
        prefix = '/teaching/lesson'
        quiz = self.post(prefix + '/start', {'language': 'en', 'lesson_id': 'everyday-articles'}, 201)['lesson']
        authored = course.lessons.load('en-everyday', quiz['lesson_id'])
        groups = authored.cards[-1].sets[0].groups
        answers = [[None] * (len(group.items or []) + len(course.lessons.GAPS.findall(group.fill or '')))
                   for group in groups]
        quiz_body = {'run_id': quiz['id'], 'answers': answers, 'seconds': 2}
        self.post(prefix + '/quiz', quiz_body)
        self.post(prefix + '/quiz', quiz_body, 409)
        skill = graph.resolve_lesson_skill('en', authored.id)
        self.conn.execute('UPDATE skill_mastery SET implicit_credit = 0.5 WHERE skill_id = ?', (skill,))
        self.conn.commit()
        card = self.conn.execute('''SELECT c.id, m.payload_json FROM review_cards c
            JOIN course_mistakes m ON c.ref_id = m.id WHERE c.kind = 'course_q' ORDER BY c.id LIMIT 1''').fetchone()
        payload = json.loads(card['payload_json'])
        answer = payload['answer'] if payload['question_type'] == 'choice' else payload['accept'][0]
        grade = {'answer': answer, 'answer_ms': 1900, 'request_id': 'its-review-first'}
        path = f'/review/cards/{card["id"]}/grade'
        self.assertTrue(self.post(path, grade)['correct'])
        self.assertTrue(self.post(path, grade)['replayed'])
        self.assertEqual(self.conn.execute('SELECT implicit_credit FROM skill_mastery WHERE skill_id=?',
                                           (skill,)).fetchone()[0], 0)

        write = self.post(prefix + '/start', {'language': 'en', 'lesson_id': 'writing-email'}, 201)['lesson']

        async def mark(_prompt, payload, model):
            return model(coverage=[dict(verdict='done', quote='', note='Covered') for _ in payload['task']['bullets']],
                         score=4, reason='Meets requirements', fixes=[], upgrade=None, next='',
                         points=[dict(id=point['id'], met=True, quote='', why='Met') for point in payload['points']])

        body = {'run_id': write['id'], 'text': 'I would like to ask about the available times for the meeting.',
                'seconds': 12}
        with patch.object(course.lesson, '_generate', side_effect=mark):
            self.post(prefix + '/submit', body)
            self.post(prefix + '/submit', body, 409)

        phases = self.conn.execute('SELECT activity, strand, active_seconds FROM study_phases ORDER BY id').fetchall()
        self.assertEqual([tuple(row) for row in phases], [
            ('lesson_quiz', 'form', 30), ('fsrs_review', 'form', 5), ('lesson_write', 'output', 60),
        ])
        rows = self.conn.execute('SELECT source, outcome, assistance FROM skill_opportunities ORDER BY rowid')
        self.assertEqual([tuple(row) for row in rows], [
            ('lesson_quiz', 0, 'independent'), ('fsrs_review', 1, 'independent'), ('lesson_write', 1, 'independent'),
        ])

    def test_all_its_api_groups_are_mounted_and_guarded(self):
        for path in ('/ulm/dashboard', '/fluency/overview', '/tblt/templates',
                     '/daily/session', '/diagnostic/latest', '/teacher/profile'):
            with self.subTest(path=path):
                url = '/api' + path + '?language=en'
                self.assertEqual(self.client.get(url, headers={'Origin': 'https://elsewhere.example'}).status_code, 403)
                self.assertEqual(self.client.get(url, headers={'Origin': 'http://localhost'}).status_code, 200)
        self.assertIsNone(daily.compute_steps(self.conn, 'zz')['ulm_summary'])


class LiveTaskTests(chat_fixture.Base):
    def test_lead_chat_grades_each_task_turn_before_prompting_ame(self):
        self.chat_setup()
        self.claude.replies = [chat_fixture.JA_REPLY] * 4
        with closing(self.connect()) as conn:
            task = tblt.start_task(conn, 'ja', template_id='ja-favors')
            self.assertEqual(task['stage'], 'awaiting_first')
        for text, stage in [('まだです。', 'elicit'), ('そうですか。', 'recast'), ('わかりません。', 'completed')]:
            events = self.run_turn(text)
            self.assertEqual(events[-1][0], 'done')
            prompt = self.claude.calls[-1]['user']
            self.assertIn(f'当前阶段指令：{stage}', prompt)
            self.assertNotIn('【此刻唯一推荐动作】', prompt)
            self.assertEqual(self.sql('SELECT stage FROM tblt_runs WHERE id=?', (task['id'],))[0][0], stage)
        self.run_turn('次の練習をしましょう。')
        self.assertNotIn('【当前微任务对话】', self.claude.calls[-1]['user'])
        rows = self.sql('SELECT id, outcome, assistance FROM skill_opportunities WHERE source = ?', ('tblt',))
        self.assertEqual([tuple(row) for row in rows], [(f'tblt:{task["id"]}', 0, 'assisted')])
        self.assertEqual(self.sql("SELECT count(*) FROM study_phases WHERE activity = 'tblt'")[0][0], 1)
