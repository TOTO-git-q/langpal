"""Course runs, review cards, and mastery through the teaching and review APIs."""
import json
import unittest
from contextlib import closing
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

try:
    from . import test_course_lessons as fixture
    from .course_support import START, DatabaseFixture, course, db, event
except ImportError:
    import test_course_lessons as fixture
    from course_support import START, DatabaseFixture, course, db, event

from app.routers import review
from app.services.learning import insights, store


class ClosureTests(fixture.Base):
    def setUp(self):
        super().setUp()
        self.client.app.include_router(review.router, prefix='/api')

    def review(self, path, *, status=200, **body):
        path = '/api/review/' + path
        response = self.client.post(path, json=body) if body else self.client.get(path)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def telemetry(self, kind, run):
        with closing(db.get_conn()) as conn:
            row = conn.execute('SELECT data_json FROM study_events WHERE kind=? AND language=? AND ref=?',
                               (kind, 'en', f'lesson:run{run}')).fetchone()
        return json.loads(row['data_json'])

    def test_quiz_mistakes_create_objective_cards_for_choice_blank_and_fill(self):
        name = 'reading-daily-life'
        authored = course.lessons.load(fixture.COURSE, name)
        original_load = course.lessons.load
        quiz_set = course.lessons.QuestionSet.model_validate({'id': 'mixed', 'groups': [{
            'text': 'The notice is about a library.',
            'fill': 'The {library} opens {early}.', 'tags': ['detail', 'informal'],
            'notes': ['The place is the library.', 'The time is early.'],
            'items': [
                {'stem': 'Which answer?', 'options': [f'Option {n}' for n in range(15)], 'answer': 14,
                 'why': 'The last option matches the notice.', 'point': 'purpose'},
                {'stem': 'Which day?', 'accept': ['Monday', 'Mon'], 'why': 'Monday is stated.', 'point': 'detail'},
                {'stem': 'Put in order.', 'chunks': ['I', 'can', 'read'], 'why': 'Subject first.', 'point': 'informal'},
            ],
        }]})
        authored = authored.model_copy(update={'cards': [
            *authored.cards[:-1], authored.cards[-1].model_copy(update={'sets': [quiz_set]})
        ]})
        with patch.object(course.lessons, 'load', side_effect=lambda course_id, lesson_id:
                          authored if (course_id, lesson_id) == (fixture.COURSE, name)
                          else original_load(course_id, lesson_id)):
            run = self.start(lesson_id=name)
            answers = [['town', 'early', 0, 'Friday', ['can', 'I', 'read']]]
            self.post('quiz', {'answers': [['town']], 'seconds': 1}, 422)
            self.assertEqual(self.review('queue?language=en&kinds=course_q')['cards'], [])
            result = self.post('quiz', {'answers': answers, 'seconds': 10})['lesson']['result']
            self.assertEqual(result['groups'], [[False, True, False, False, False]])
            self.post('quiz', {'answers': answers, 'seconds': 10}, 409)

        with closing(db.get_conn()) as conn:
            sources = conn.execute('SELECT id, point_id, run_id FROM course_mistakes ORDER BY id').fetchall()
        self.assertEqual([tuple(row) for row in sources], [
            (f"q:{run['id']}:0:0", 'purpose', run['id']),
            (f"q:{run['id']}:0:1", 'detail', run['id']),
            (f"q:{run['id']}:0:3", 'detail', run['id']),
        ])
        cards = self.review('queue?language=en&kinds=course_q')['cards']
        self.assertEqual(len(cards), 3)
        by_question = {card['question']: card for card in cards}
        choice, blank, fill = (by_question[key] for key in ('Which answer?', 'Which day?', 'The ____ opens ….'))
        for card in cards:
            self.assertEqual((card['course_id'], card['lesson_id'], card['title'], card['state']),
                             (fixture.COURSE, name, authored.title, 'new'))
            self.assertNotIn('answer', card)
            self.assertNotIn('accept', card)
        self.assertEqual((choice['question_type'], len(choice['options'])), ('choice', 15))
        self.assertEqual(fill['paragraph'], 'The ____ opens ____.')
        self.assertEqual(fill['question_type'], 'blank')

        url = f"cards/{choice['id']}"
        self.review(url + '/reveal', answer='14', status=422)
        self.review(url + '/grade', answer=15, request_id='out-of-range', status=422)
        revealed = self.review(url + '/reveal', answer=14)
        self.assertTrue(revealed['correct'])
        self.assertEqual(revealed['back'], {'answer': 14, 'accept': None,
                         'explanation': 'The last option matches the notice.', 'lesson_id': name,
                         'course_id': fixture.COURSE})
        graded = self.review(url + '/grade', rating=1, answer=14, request_id='choice-good')
        self.assertEqual((graded['rating'], graded['correct']), (3, True))
        wrong = self.review(url + '/grade', rating=4, answer=0, request_id='choice-wrong')
        self.assertEqual((wrong['rating'], wrong['correct']), (1, False))

        url = f"cards/{blank['id']}"
        revealed = self.review(url + '/reveal', answer='  ＭＯＮ  ')
        self.assertTrue(revealed['correct'])
        self.assertEqual(revealed['back']['accept'], ['Monday', 'Mon'])
        self.assertEqual(self.review(url + '/grade', rating=1, request_id='blank-from-reveal')['rating'], 3)
        self.assertEqual(self.review(url + '/grade', rating=4, answer='   ', request_id='blank-wrong')['rating'], 1)

        url = f"cards/{fill['id']}"
        revealed = self.review(url + '/reveal', answer='LIBRARY')
        self.assertTrue(revealed['correct'])
        self.assertEqual(revealed['back']['explanation'], 'The place is the library.')
        self.assertEqual(self.review(url + '/grade', answer='library', request_id='fill-good')['rating'], 3)
        data = self.telemetry('reading', run['id'])
        self.assertEqual((data['correct'], data['total']), (1, 5))
        self.assertEqual(data['items'], [{'type': tag, 'correct': ok} for tag, ok in [
            ('detail', False), ('detail', True), ('attitude', False), ('detail', False), ('detail', False),
        ]])

    def test_listening_quiz_records_a_tag_and_result_for_each_item(self):
        name = 'listening-conversation'
        run = self.start(lesson_id=name)
        source = fixture.authored(name)['cards'][-1]['sets'][0]
        answers = [fixture.key(group) for group in source['groups']]
        answers[0][1] = None
        done = self.post('quiz', {'answers': answers, 'seconds': 20})['lesson']
        data = self.telemetry('listening', run['id'])
        tags = ['inference' if item['point'] == 'implied' else 'detail'
                for group in source['groups'] for item in group['items']]
        checks = [ok for group in done['result']['groups'] for ok in group]
        self.assertEqual(data['items'], [{'type': tag, 'correct': ok} for tag, ok in zip(tags, checks)])
        self.assertEqual((data['correct'], data['total']), (sum(checks), len(checks)))
        self.assertTrue(all(item['type'] in insights.LISTENING_TYPES for item in data['items']))

    def test_jlpt_section_tags_use_the_course_and_lesson_ids(self):
        n1 = SimpleNamespace(id='n1')
        for venue, names in (
            ('reading', ('short', 'mid', 'long', 'claim', 'integrated', 'search')),
            ('listening', ('task', 'points', 'gist', 'response', 'integrated')),
        ):
            for section in names:
                with self.subTest(venue=venue, section=section):
                    slug = 'point' if section == 'points' else section
                    lesson = SimpleNamespace(id=f'{venue}-{slug}-method', exam='')
                    tag = course.lesson._quiz_tag(venue, n1, lesson, 'inference')
                    self.assertEqual(tag, f'jlpt_{section}')
                    self.assertIn(tag, insights.TYPES[venue])

    def test_writing_fixes_create_self_rated_cards(self):
        fixes = fixture.sheet()['fixes'] + [
            {'from': 'what should I do', 'to': 'what I should do', 'rule': 'Use statement order.'},
            {'from': 'a quote outside the essay', 'to': 'different', 'rule': 'Discard this fix.'},
        ]
        done = self.finish(answer=fixture.sheet(fixes=fixes))
        with closing(db.get_conn()) as conn:
            sources = conn.execute('SELECT id, point_id FROM course_mistakes ORDER BY id').fetchall()
        self.assertEqual([tuple(row) for row in sources], [(f"w:{done['id']}:{n}", '') for n in range(2)])
        cards = self.review('queue?language=en&kinds=writing_fix')['cards']
        self.assertEqual(len(cards), 2)
        for fix in fixes[:2]:
            card = next(card for card in cards if card['sentence'] == fix['from'])
            self.assertEqual((card['lesson_id'], card['hint']), ('writing-email', fix['rule']))
            self.assertNotIn('better', card)
            path = f"cards/{card['id']}"
            reveal = self.client.post('/api/review/' + path + '/reveal', json={})
            self.assertEqual(reveal.status_code, 200, reveal.text)
            self.assertFalse(reveal.json()['peeked'])
            self.assertIsNone(reveal.json()['correct'])
            self.assertEqual(reveal.json()['back'], {
                'original': fix['from'], 'better': fix['to'], 'rule': fix['rule'],
                'lesson_id': 'writing-email', 'course_id': fixture.COURSE,
            })
            self.review(path + '/grade', answer=1, request_id='writing-needs-rating', status=422)
            graded = self.review(path + '/grade', rating=2, request_id=f"writing-{card['id']}")
            self.assertEqual(graded['rating'], 2)
            self.assertNotIn('correct', graded)

    def test_pretest_exposes_study_cards_only_after_the_quiz(self):
        name = 'reading-daily-life'
        authored = fixture.authored(name)
        source = authored['cards'][-1]['sets'][0]
        run = self.start(lesson_id=name, mode='pretest')
        self.assertEqual((run['mode'], run['study_cards_count'], run['study_cards']),
                         ('pretest', len(authored['cards']) - 1, []))
        self.assertEqual([(card['id'], card['title']) for card in run['cards']],
                         [(authored['cards'][-1]['id'], authored['cards'][-1]['title'])])
        self.assertNotIn('answer', run['set']['groups'][0]['items'][0])
        self.assertEqual(self.view()['study_cards'], [])
        done = self.post('quiz', {'answers': [fixture.key(group) for group in source['groups']],
                                  'seconds': 30})['lesson']
        self.assertTrue(done['ended'])
        self.assertEqual(done['study_cards'], authored['cards'][:-1])
        self.assertEqual(self.view()['study_cards'], done['study_cards'])

    def test_full_and_practice_modes_preserve_legacy_run_behavior(self):
        name = 'reading-daily-life'
        full = self.start(lesson_id=name)
        self.assertEqual(full['mode'], 'full')
        self.assertEqual(len(full['cards']), full['study_cards_count'] + 1)
        practice = self.start(lesson_id=name, mode='practice')
        self.assertEqual((practice['mode'], len(practice['cards']), practice['cards'][0]['title']),
                         ('practice', 1, '限时练习'))
        run = self.start(lesson_id=name, practice=True, mode='pretest')
        self.assertEqual((run['mode'], run['study_cards']), ('practice', []))
        with closing(db.get_conn()) as conn, conn:
            conn.execute("UPDATE course_lessons SET log_json=json_remove(log_json, '$.mode') WHERE id=?", (run['id'],))
        self.assertEqual(self.view(), run)
        self.post('start', {'language': 'en', 'mode': 'invalid'}, 422)


class ProgressTests(DatabaseFixture, unittest.TestCase):
    def test_mastery_counts_distinct_context_dates_and_uses_the_latest_result(self):
        unit = self.units[0]
        key = unit.id, unit.points[0].id
        first = event(self.outline)
        duplicate = event(self.outline, 2, at=START + timedelta(hours=1))
        later = event(self.outline, 3, at=START + timedelta(days=1))
        different = event(self.outline, 4, context='b', at=START + timedelta(days=1))
        miss = event(self.outline, 5, at=START + timedelta(days=2), result='miss')
        invalid = event(self.outline, 6, at=START + timedelta(days=3), point_key='old', result='miss')

        def progress(rows, now=START + timedelta(days=2)):
            return course.state.fold(rows, self.outline, now)['points'][key]

        self.assertEqual(progress([])['mastery'], 'new')
        self.assertEqual(progress([miss])['mastery'], 'learning')
        learned = progress([first, duplicate])
        self.assertEqual((learned['status'], learned['mastery'], learned['successes']), ('known', 'learned', 1))
        due = START + timedelta(days=3, hours=1)
        self.assertFalse(progress([duplicate, first], due - timedelta(seconds=1))['review_due'])
        self.assertTrue(progress([duplicate, first], due)['review_due'])
        mastered = progress([later, first, different, duplicate, invalid], due + timedelta(days=10))
        self.assertEqual((mastered['mastery'], mastered['successes'], mastered['review_due']), ('mastered', 3, False))
        regressed = progress([miss, later, first, duplicate])
        self.assertEqual((regressed['status'], regressed['mastery'], regressed['successes']), ('known', 'learned', 2))
        self.assertEqual((regressed['last_at'], regressed['last_result'], regressed['review_due']),
                         (START + timedelta(days=2), 'miss', True))

    def test_overview_includes_due_units_only_for_the_active_course(self):
        unit = self.units[0]
        with patch('app.services.hooks.emit_soon'):
            self.write(*(event(self.outline, n + 1, point=n) for n in range(len(unit.points))))
        self.now = START + timedelta(days=3)
        with closing(self.connect()) as conn, conn:
            folded = course.state.fold(self.rows(), self.outline, self.now)
            self.assertEqual(folded['unit_meta'][unit.id], {'mastery': 'learned', 'review_due': True})
            active = course.planner.overview(conn, 'ja', self.now)
            self.assertEqual(active['counts']['known'], len(unit.points))
            self.assertEqual(active['due_units'], [{'unit_id': unit.id, 'title': unit.title, 'reason': '需要复查'}])
            first = active['units'][0]
            self.assertEqual((first['status'], first['mastery'], first['review_due']), ('known', 'learned', True))
            self.assertTrue(all(point['review_due'] and point['mastery'] == 'learned' for point in first['points']))
            course.save_language_settings(conn, 'ja', course.Teaching(mode='off', preset=self.outline.id))
            paused = course.planner.overview(conn, 'ja', self.now)
            self.assertEqual(paused['due_units'], [])
            self.assertEqual(paused['units'], active['units'])


class MigrationTests(DatabaseFixture, unittest.TestCase):
    def test_schema_upgrade_keeps_review_state_and_history_and_sync_removes_orphans(self):
        with closing(self.connect()) as conn, conn:
            course.lesson.ensure(conn)
            conn.execute("""INSERT INTO course_mistakes (id,kind,language,course_id,lesson_id,run_id,payload_json,created_at)
                VALUES ('q:1:0:0','course_q','ja','c','l',1,'{}','2026-11-13')""")
            vocab = conn.execute("""INSERT INTO vocab_entries
                (language,lemma,meaning,created_at) VALUES ('ja','朝','morning','2026-11-13')""").lastrowid
            conn.execute("""INSERT INTO review_cards
                (id,kind,language,ref_table,ref_id,state,stability,reps)
                VALUES (7,'vocab','ja','vocab_entries',?,'review',5.0,2)""", (str(vocab),))
            conn.execute("""INSERT INTO review_log (id,card_id,at,rating,request_id)
                VALUES (17,7,'2026-11-13',3,'legacy-grade')""")
            card_before = tuple(conn.execute('SELECT * FROM review_cards WHERE id=7').fetchone())
            log_before = tuple(conn.execute('SELECT * FROM review_log WHERE id=17').fetchone())
            store.migrate(conn)
            store.sync(conn)
            self.assertEqual(tuple(conn.execute('SELECT * FROM review_cards WHERE id=7').fetchone()), card_before)
            self.assertEqual(tuple(conn.execute('SELECT * FROM review_log WHERE id=17').fetchone()), log_before)
            self.assertEqual(conn.execute('PRAGMA foreign_keys').fetchone()[0], 1)
            self.assertEqual(conn.execute('PRAGMA foreign_key_check').fetchall(), [])
            sources = conn.execute("SELECT ref_id,state FROM review_cards WHERE kind='course_q'").fetchall()
            self.assertEqual([tuple(row) for row in sources], [('q:1:0:0', 'new')])
            conn.execute("""INSERT INTO review_log (card_id,at,rating)
                            SELECT id,'2026-11-13',3 FROM review_cards WHERE kind='course_q'""")
            conn.execute("DELETE FROM course_mistakes WHERE id='q:1:0:0'")
            store.sync(conn)
            self.assertEqual(conn.execute("SELECT count(*) FROM review_cards WHERE kind='course_q'").fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT id FROM review_log').fetchone()[0], 17)
            self.assertEqual(conn.execute('SELECT count(*) FROM review_log').fetchone()[0], 1)
