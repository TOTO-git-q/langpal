"""Built-in course validation and executable TBLT contracts."""
import json
import sqlite3
import sys
import tempfile
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
from app.routers import tblt as api
from app.services.course import lessons
from app.services.learning import tblt


@contextmanager
def test_database_file():
    with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as handle:
        path = Path(handle.name)
    try:
        yield path
    finally:
        path.unlink()


COURSES = {
    'en': (
        '英语日常与职场实用主线',
        {'foundation', 'listening', 'speaking', 'writing'},
        {
            'phonology': ('listening', 'table check quiz'),
            'articles': ('writing', 'facts table check quiz'),
            'tense': ('writing', 'facts table check quiz'),
            'collocations': ('reading', 'facts table check quiz'),
            'clauses': ('reading', 'steps table check quiz'),
            'connectors': ('reading', 'steps table check quiz'),
            'speech': ('speaking', 'table check quiz'),
            'errands': ('speaking', 'steps table check quiz'),
            'register': ('writing', 'table check quiz'),
            'work': ('writing', 'skeleton rubric model write'),
        },
    ),
    'ja': (
        '日语生活与职场实用主线',
        {'foundation', 'grammar', 'listening', 'pragmatics'},
        {
            'mora': ('listening', 'table check quiz'),
            'kanji': ('reading', 'facts table check quiz'),
            'kana': ('reading', 'table check quiz'),
            'particles': ('writing', 'table check quiz'),
            'conjugation': ('writing', 'table check quiz'),
            'speech': ('speaking', 'table check quiz'),
            'keigo': ('speaking', 'table check quiz'),
            'listening': ('listening', 'steps check quiz'),
            'life': ('speaking', 'steps table check quiz'),
            'work': ('writing', 'skeleton rubric model write'),
        },
    ),
}

# Each task has a complete answer, meaning conveyed without the target contrast,
# a factual omission with the form preserved, and an answer in the transfer scenario.
ANSWERS = {
    'en-reschedule': (
        'Could you move booking BK42 to Friday at three?',
        'BK42. Friday at 3.',
        'Could you move my booking to Friday at 3?',
        'Could you move booking HM71 to Monday at ten?',
    ),
    'en-parcel': (
        'Could you collect parcel P-17 on Thursday morning?',
        'P-17, Thursday morning.',
        'Could you collect parcel P-17?',
        'Please pick up K-53 on Saturday afternoon.',
    ),
    'en-visitor-badge': (
        'You can collect your badge at the west desk under Maya Chen.',
        'Maya Chen, west desk.',
        'You can collect your badge at the west desk.',
        'Please pick up your badge at east reception under Leo Park.',
    ),
    'en-route': (
        'Take the Blue Line. Skip the Express Bus because it arrives at 9:10.',
        'Take the Blue Line. The Express Bus arrives at 9:10.',
        'Skip the Express Bus because it arrives at 9:10.',
        'Take the River Shuttle. Skip the Green Tram because it arrives at 5:40.',
    ),
    'en-room': (
        'Book Cedar Room. Skip Pine Room because it seats only eight.',
        'Book Cedar Room. Pine Room seats only eight.',
        'Skip Pine Room because it seats only eight.',
        'Book Oak Room. Skip Maple Room because it holds only 14.',
    ),
    'en-budget': (
        'Choose Locker Pickup. Skip Courier Drop because it costs $16.',
        'Choose Locker Pickup. Courier Drop costs $16.',
        'Skip Courier Drop because it costs $16.',
        'Choose Standard Post. Skip Same-Day Delivery because it costs $28.',
    ),
    'en-professor': (
        'Dear Professor Lee, could you please send the slides by Friday? Hey Jo, can you send the slides by Friday?',
        'Professor Lee, send the slides by Friday. Jo, send the slides by Friday.',
        'Dear Professor Lee, could you send the slides by Friday? Hey Jo, can you send the slides?',
        'Dear Professor Patel, could you send the syllabus by Tuesday? Hey Kai, can you send the syllabus by Tuesday?',
    ),
    'en-manager': (
        'Dear Ms. Rivera, could you review the draft by noon? Hey Sam, can you review the draft by noon?',
        'Ms Rivera, review the draft by noon. Sam, review the draft by noon.',
        'Dear Ms Rivera, could you review the draft? Hey Sam, can you review the draft by noon?',
        'Dear Mr. Sato, could you review the agenda by Monday? Hey Imani, can you review the agenda by Monday?',
    ),
    'en-neighbor': (
        'Dear Manager Morgan, could you hold the key until six? Hey Dee, can you hold the key until six?',
        'Manager Morgan, hold the key until six. Dee, hold the key until six.',
        'Dear Manager Morgan, could you hold the key until six? Hey Dee, can you hold the key?',
        'Dear Manager Ellis, could you hold the bag until eight? Hey Rui, can you hold the bag until eight?',
    ),
    'en-articles': (
        'I found an umbrella. The umbrella is at the front desk.',
        'I found one umbrella. It is at the front desk.',
        'I found an umbrella. The umbrella is in storage.',
        'I found a flashlight. The flashlight is in the security office.',
    ),
    'en-tense': (
        'I received the report yesterday. I have finished the edits, so you can use it.',
        'I did receive the report yesterday. The edits are done, so you can use it.',
        'I received the report yesterday. I have finished the edits.',
        "I drafted the report on Monday. I've added the figures, so the team can use the report.",
    ),
    'en-although': (
        'Although the train is delayed, the help desk is still open.',
        'The train is delayed, but the help desk is still open.',
        'Although the train is delayed, the help desk has closed.',
        'Although the lobby is closed, the cafe is still open.',
    ),
    'ja-booking': (
        '林と申します。予約を金曜日の午後３時に変更していただけますか。',
        '予約名は林です。希望時間は金曜日の午後3時です。',
        '林と申します。予約を変更していただけますか。',
        '中村と申します。予約を火曜日の午前11時に変更していただけますか。',
    ),
    'ja-parcel': (
        '木曜日の午前にＰ－２７の荷物を受け取ってくれる？',
        'P-27の荷物です。木曜日の午前です。',
        'P-27の荷物を受け取ってくれる？',
        '土曜の午後にK-38の荷物を受け取ってくれる？',
    ),
    'ja-clinic': (
        '昨夜からのどが痛いです。診ていただけますか。',
        '昨夜からのどが痛いです。',
        'のどが痛いです。診ていただけますか。',
        '今朝からせきが出ています。診ていただけますか。',
    ),
    'ja-route': (
        '青線にしましょう。赤線は9時20分着なので間に合いません。',
        '青線にしましょう。赤線は9時20分着です。',
        '赤線は9時20分着なので間に合いません。',
        '緑線にしましょう。黄線は16時15分着なので間に合いません。',
    ),
    'ja-room': (
        '桜の間にしましょう。梅の間は８人までなので使えません。',
        '桜の間にしましょう。梅の間は8人までです。',
        '梅の間は8人までなので使えません。',
        '松の間にしましょう。竹の間は14人までなので使えません。',
    ),
    'ja-budget': (
        '通常便にしましょう。当日便は1400円かかるので選べません。',
        '通常便にしましょう。当日便は1400円です。',
        '当日便は1400円かかるので選べません。',
        '店頭受取にしましょう。特急配達は2500円かかるので選べません。',
    ),
    'ja-professor': (
        '田中先生、金曜日までにスライドを送っていただけますか。ユキ、金曜日までにスライドを送ってくれる？',
        '田中先生、金曜日までにスライドを送って。ユキ、金曜日までにスライドを送って。',
        '田中先生、スライドを送っていただけますか。ユキ、金曜日までにスライドを送ってくれる？',
        '木村先生、水曜日までにシラバスを送っていただけますか。レン、水曜日までにシラバスを送ってくれる？',
    ),
    'ja-manager': (
        '佐藤店長、正午までにシフト表を確認していただけますか。ミナ、正午までにシフト表を確認してくれる？',
        '佐藤店長、正午までにシフト表を確認して。ミナ、正午までにシフト表を確認して。',
        '佐藤店長、シフト表を確認していただけますか。ミナ、シフト表を確認してくれる？',
        '山田店長、17時までに発注表を確認していただけますか。ソラ、17時までに発注表を確認してくれる？',
    ),
    'ja-neighbor': (
        '管理人さん、午後6時まで鍵を預かっていただけますか。ハル、午後6時まで鍵を預かってくれる？',
        '管理人さん、午後6時まで鍵を預かって。ハル、午後6時まで鍵を預かって。',
        '管理人さん、鍵を預かっていただけますか。ハル、午後6時まで鍵を預かってくれる？',
        '受付の方、午後8時までかばんを預かっていただけますか。ナオ、午後8時までかばんを預かってくれる？',
    ),
    'ja-particles': (
        '田中さんが受付で佐藤さんに鍵を渡しました。佐藤さんが受付で田中さんに鍵を渡しました。',
        '田中さんが受付で佐藤さんに鍵を渡しました。田中さんが受付で佐藤さんに鍵を渡しました。',
        '田中さんが玄関で佐藤さんに鍵を渡しました。佐藤さんが玄関で田中さんに鍵を渡しました。',
        '山田さんが事務所で鈴木さんに資料を渡しました。鈴木さんが事務所で山田さんに資料を渡しました。',
    ),
    'ja-favors': (
        '高橋さんが書類を直してくれました。私は高橋さんに書類を直してもらいました。',
        '高橋さんが書類を直してくれました。助かりました。',
        '高橋さんが原稿を直してくれました。私は高橋さんに原稿を直してもらいました。',
        '小林さんが荷物を運んでくれました。私は小林さんに荷物を運んでもらいました。',
    ),
    'ja-keigo': (
        'お客様が案内状をお読みになりました。こちらはお客様から返信をいただきました。',
        'お客様が案内状を読みました。当方はお客様から返信を受け取りました。',
        'お客様が資料をお読みになりました。こちらはお客様から返信をいただきました。',
        'お客様が第一案をお選びになりました。お客様から申込書をいただきました。',
    ),
}


class EverydayCourses(unittest.TestCase):
    def test_built_in_lessons_validate_and_have_required_cards(self):
        catalog = lessons.courses()
        for language, (title, sections, expected_lessons) in COURSES.items():
            course_id = language + '-everyday'
            course = catalog[course_id]
            self.assertEqual((course.version, course.id, course.language, course.title), (3, course_id, language, title))
            self.assertEqual(len(course.sections), len(sections))
            self.assertEqual({section.id for section in course.sections}, sections)
            lesson_ids = [ident for section in course.sections for ident in section.lessons]
            self.assertCountEqual(lesson_ids, ['everyday-' + name for name in expected_lessons])
            files = (lessons.DIRECTORY / course_id).glob('*.json')
            self.assertCountEqual([path.stem for path in files], ['course', *lesson_ids])
            for name, (skill, card_types) in expected_lessons.items():
                with self.subTest(course=course_id, lesson=name):
                    lesson = lessons.load(course_id, 'everyday-' + name)
                    self.assertEqual(lesson.skill, skill)
                    self.assertEqual([card.type for card in lesson.cards], card_types.split())
                    self.assertTrue(lesson.sources)
                    self.assertTrue(lesson.points)
                    self.assertEqual(len({card.id for card in lesson.cards}), len(lesson.cards))
                    self.assertEqual(len({point.id for point in lesson.points}), len(lesson.points))
                    if skill == 'listening':
                        check, quiz = lesson.cards[-2:]
                        groups = check.groups + [group for item in quiz.sets for group in item.groups]
                        self.assertTrue(all(group.audio and group.audio.lines for group in groups))


class TaskEngine(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)

    def test_all_contracts_distinguish_facts_forms_and_transfer(self):
        ids = []
        for language in ('en', 'ja'):
            graph = json.loads((ROOT / 'backend/app/data/curriculum' / f'graph_{language}.json').read_text('utf-8'))
            skills = {node['id'] for node in graph['nodes']}
            templates = tblt.list_templates(language)
            self.assertEqual(Counter(task['template_type'] for task in templates), {
                'info_gap': 3, 'reasoning_gap': 3, 'pragmatic_register': 3, 'forced_target': 3,
            })
            for contract in templates:
                ident = contract['id']
                ids.append(ident)
                self.assertIn(contract['primary_skill'], skills)
                complete, no_form, no_fact, transfer = ANSWERS[ident]
                for label, text, expected in (
                    ('complete', complete, (True, True)),
                    ('absent contrast', no_form, (True, False)),
                    ('absent fact', no_fact, (False, True)),
                    ('transfer', transfer, (True, True)),
                ):
                    with self.subTest(template=ident, scenario=label):
                        run = tblt.start_task(self.conn, language, template_id=ident, transfer=label == 'transfer')
                        self.assertNotIn('patterns', json.dumps(run))
                        self.assertEqual(run['is_transfer'], label == 'transfer')
                        self.assertEqual(run['learner_facts'], (
                            contract['transfer_variant']['learner_facts'] if run['is_transfer'] else contract['learner_facts']
                        ))
                        result = tblt.evaluate_turn(self.conn, run['id'], text)
                        self.assertEqual((result['fact_ok'], result['form_ok']), expected)
                        if all(expected):
                            self.assertEqual(result['outcome'], 'independent_pass')
                            self.assertTrue(result['mastery_eligible'])
                            self.assertEqual(result['missing_slots'], [])
                            self.assertEqual(result['transfer_available'], label != 'transfer')
                        else:
                            self.assertEqual(result['stage'], 'elicit')
                            kind = 'form' if result['fact_ok'] else 'fact'
                            by_id = {slot['id']: slot['kind'] for slot in run['required_slots']}
                            self.assertEqual({by_id[slot] for slot in result['missing_slots']}, {kind})
        self.assertCountEqual(ids, ANSWERS.keys())

    def test_outcomes_prompt_and_output_logging(self):
        for failures, expected in enumerate(('independent_pass', 'prompted_repair', 'recast_uptake', 'needs_review')):
            with self.subTest(outcome=expected):
                run = tblt.start_task(self.conn, 'en', template_id='en-articles')
                self.assertEqual((run['stage'], run['attempts']), ('awaiting_first', 0))
                task = next(task for task in tblt.list_templates('en') if task['id'] == run['template_id'])
                prompt = tblt.active_prompt_block(self.conn, 'en')
                self.assertEqual(len(prompt.splitlines()), 4)
                self.assertIn(task['opening_line'], prompt)
                self.assertNotIn(task['recast_line'], prompt)
                for index in range(min(failures, 2)):
                    step = tblt.evaluate_turn(self.conn, run['id'], 'I am ready.')
                    self.assertEqual(step['stage'], ('elicit', 'recast')[index])
                    self.assertEqual(step['attempts'], index + 1)
                    self.assertIsNone(step['ended_at'])
                    self.assertEqual(tblt.active_run(self.conn, 'en'), step)
                    prompt = tblt.active_prompt_block(self.conn, 'en')
                    self.assertEqual(len(prompt.splitlines()), 4)
                    self.assertIn(step['partner_directive'], prompt)
                    if index == 0:
                        self.assertEqual(step['partner_directive'], task['elicit_directive'])
                        self.assertNotIn('recast_line', step)
                        self.assertNotIn(task['recast_line'], prompt)
                    else:
                        self.assertEqual(step['recast_line'], task['recast_line'])
                        self.assertIn('invite the learner', prompt)
                text = 'Still ready.' if expected == 'needs_review' else ANSWERS['en-articles'][0].upper()
                result = tblt.evaluate_turn(self.conn, run['id'], text)
                self.assertEqual(result['attempts'], min(failures + 1, 3))
                self.assertEqual((result['stage'], result['outcome']), ('completed', expected))
                self.assertEqual(result['mastery_eligible'], expected == 'independent_pass')
                self.assertTrue(result['ended_at'])
                self.assertTrue(result['transfer_available'])
                self.assertIsNone(tblt.active_run(self.conn, 'en'))
                self.assertEqual(tblt.active_prompt_block(self.conn, 'en'), '')
                with self.assertRaises(tblt.RunClosed):
                    tblt.evaluate_turn(self.conn, run['id'], text)
                log, = self.conn.execute('SELECT log_json FROM tblt_runs WHERE id = ?', (run['id'],)).fetchone()
                self.assertEqual(len(json.loads(log)), result['attempts'])
        self.assertEqual(self.conn.execute('SELECT language, strand, activity, active_seconds FROM study_phases').fetchall(),
                         [('en', 'output', 'tblt', 90)] * 4)

    def test_stop_explicit_template_skill_and_least_recently_used(self):
        self.assertIsNone(tblt.active_run(self.conn, 'en'))
        templates = tblt.list_templates('en')
        selected = tblt.start_task(self.conn, 'en', skill_id='en.f.articles_det', template_id='en-tense')
        other = tblt.start_task(self.conn, 'ja', template_id='ja-favors')
        self.assertEqual(selected['template_id'], 'en-tense')
        with self.assertRaises(ValueError):
            tblt.start_task(self.conn, 'en', template_id='ja-favors')
        self.assertEqual(tblt.active_run(self.conn, 'en'), selected)
        next_run = tblt.start_task(self.conn, 'en', skill_id='en.f.articles_det')
        self.assertEqual(next_run['template_id'], 'en-articles')
        stopped = tblt.stop_task(self.conn, selected['id'])
        self.assertEqual(stopped['outcome'], 'stopped')
        self.assertTrue(stopped['ended_at'])
        self.assertEqual(tblt.active_run(self.conn, 'ja'), other)
        recent = [selected['template_id'], next_run['template_id']]
        for _ in range(len(templates) - 2):
            recent.append(tblt.start_task(self.conn, 'en', skill_id='unmapped-skill')['template_id'])
        self.assertCountEqual(recent, [task['id'] for task in templates])
        fresh = tblt.start_task(self.conn, 'en')
        self.assertEqual(fresh['template_id'], selected['template_id'])
        self.assertEqual(tblt.stop_task(self.conn, fresh['id'])['outcome'], 'stopped')
        self.assertIsNone(tblt.active_run(self.conn, 'en'))
        self.assertIsNone(self.conn.execute("SELECT name FROM sqlite_master WHERE name = 'study_phases'").fetchone())

    def test_failed_output_write_rolls_back_completion_and_attempt(self):
        first = tblt.start_task(self.conn, 'en', template_id='en-articles')
        tblt.evaluate_turn(self.conn, first['id'], ANSWERS['en-articles'][0])
        run = tblt.start_task(self.conn, 'en', template_id='en-articles')
        self.conn.execute("""CREATE TRIGGER stop_output BEFORE INSERT ON study_phases
                             BEGIN SELECT RAISE(ABORT, 'test insert failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            tblt.evaluate_turn(self.conn, run['id'], ANSWERS['en-articles'][0])
        self.assertEqual(tblt.active_run(self.conn, 'en'), run)
        self.conn.execute('DROP TRIGGER stop_output')
        self.assertEqual(tblt.evaluate_turn(self.conn, run['id'], ANSWERS['en-articles'][0])['outcome'],
                         'independent_pass')

    def test_completing_same_run_concurrently_logs_once(self):
        with test_database_file() as database:
            with closing(sqlite3.connect(database)) as conn:
                run = tblt.start_task(conn, 'en', template_id='en-articles')

            def attempt():
                with closing(sqlite3.connect(database)) as conn:
                    try:
                        return tblt.evaluate_turn(conn, run['id'], ANSWERS['en-articles'][0])['outcome']
                    except tblt.RunClosed:
                        return 'closed'

            with ThreadPoolExecutor(max_workers=2) as workers:
                futures = [workers.submit(attempt) for _ in range(2)]
                self.assertCountEqual([future.result() for future in futures], ['independent_pass', 'closed'])
            with closing(sqlite3.connect(database)) as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM study_phases').fetchone(), (1,))

    def test_wrong_booking_time_and_shortcuts_fail(self):
        book = tblt.start_task(self.conn, 'en', template_id='en-reschedule')
        wrong = tblt.evaluate_turn(self.conn, book['id'], 'Could you move BK42 to Friday at 3:30?')
        self.assertFalse(wrong['fact_ok'])
        wrong = tblt.evaluate_turn(self.conn, book['id'], 'Could you move BK42 from Friday at 3 to Tuesday?')
        self.assertFalse(wrong['fact_ok'])
        run = tblt.start_task(self.conn, 'en', template_id='en-although')
        wrong = tblt.evaluate_turn(self.conn, run['id'], 'Although the help desk is still open, the train is delayed.')
        self.assertTrue(wrong['fact_ok'])
        self.assertFalse(wrong['form_ok'])
        run = tblt.start_task(self.conn, 'ja', template_id='ja-favors')
        swapped = '高橋さんが書類を直してくれました。私は高橋さんに原稿を直してもらいました。'
        wrong = tblt.evaluate_turn(self.conn, run['id'], swapped)
        self.assertTrue(wrong['fact_ok'])
        self.assertFalse(wrong['form_ok'])


class TaskAPI(unittest.TestCase):
    def test_endpoints_enforce_same_origin_and_keep_patterns_private(self):
        app = FastAPI()
        app.include_router(api.router, prefix='/api')
        with test_database_file() as database:
            with TestClient(app) as client, patch.object(
                api, 'get_conn', side_effect=lambda: sqlite3.connect(database)
            ) as get_conn:
                requests = (
                    ('GET', 'templates?language=en', None),
                    ('GET', 'active?language=en', None),
                    ('POST', 'start', {'language': 'en'}),
                    ('POST', 'turn', {'run_id': 1, 'text': 'test'}),
                    ('POST', 'stop', {'run_id': 1}),
                )
                for method, path, body in requests:
                    for headers in ({'Origin': 'https://other.example'}, {'Sec-Fetch-Site': 'same-site'}):
                        with self.subTest(method=method, path=path, headers=headers):
                            response = client.request(method, '/api/tblt/' + path, headers=headers, json=body)
                            self.assertEqual(response.status_code, 403)
                get_conn.assert_not_called()
                client.headers.update({'Origin': 'http://testserver', 'Sec-Fetch-Site': 'same-origin'})
                catalog = client.get('/api/tblt/templates?language=ja')
                self.assertEqual(catalog.status_code, 200)
                self.assertEqual(len(catalog.json()), 12)
                self.assertNotIn('patterns', catalog.text)
                self.assertIsNone(client.get('/api/tblt/active?language=ja').json())
                payload = {'language': 'ja', 'template_id': 'ja-favors', 'transfer': True}
                start = client.post('/api/tblt/start', json=payload)
                self.assertEqual(start.status_code, 201)
                run = start.json()
                self.assertNotIn('patterns', start.text)
                self.assertEqual(client.get('/api/tblt/active?language=ja').json(), run)
                text = ANSWERS['ja-favors'][3]
                turn = client.post('/api/tblt/turn', json={'run_id': run['id'], 'text': text})
                self.assertEqual(turn.status_code, 200)
                self.assertEqual(turn.json()['outcome'], 'independent_pass')
                self.assertNotIn('patterns', turn.text)
                self.assertEqual(client.post('/api/tblt/turn', json={'run_id': run['id'], 'text': text}).status_code, 409)
                fresh = client.post('/api/tblt/start', json=payload).json()
                stop = client.post('/api/tblt/stop', json={'run_id': fresh['id']})
                self.assertEqual(stop.status_code, 200)
                self.assertEqual(stop.json()['outcome'], 'stopped')
                self.assertIsNone(client.get('/api/tblt/active?language=ja').json())
                self.assertEqual(client.post('/api/tblt/stop', json={'run_id': 9999}).status_code, 404)
                self.assertEqual(client.get('/api/tblt/templates?language=fr').status_code, 422)


if __name__ == '__main__':
    unittest.main()
