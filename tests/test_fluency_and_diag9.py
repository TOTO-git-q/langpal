"""Offline fluency and nine-minute diagnostic tests against real SQLite tables."""
import json
import math
import unittest
from datetime import timedelta
from unittest.mock import patch

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from tests.test_diagnostic import DatabaseTest

from app.routers import diagnostic as diagnostic_api
from app.routers import fluency as fluency_api
from app.services.learning import diagnostic, fluency, profile, store


PRODUCTION = {
    'en': 'Could we move our appointment to Thursday at 3 p.m.? Please let me know if that works. Thank you!',
    'ja': 'すみません、電車が遅れていて１５分ほど遅れます。先に始めていただけますか。',
}


class FluencyTests(DatabaseTest):
    def test_bank_sizes_unseen_genre_baseline_and_read_feedback(self):
        for language, lo, hi in [('en', 150, 220), ('ja', 260, 380)]:
            with self.subTest(language=language):
                for bank in (fluency.PASSAGES, fluency.LISTENING, fluency.WRITING, fluency.SPEAKING):
                    self.assertEqual(len(bank[language]), 6)
                for _, _, text, questions in fluency.PASSAGES[language]:
                    self.assertLessEqual(lo, fluency.unit_count(language, text))
                    self.assertLessEqual(fluency.unit_count(language, text), hi)
                    self.assertEqual(len(questions), 2)
        run = fluency.start_speed_read(self.conn, 'en')
        self.assertEqual(run['target_rate'], 200)
        self.assertEqual(fluency.start_speed_read(self.conn, 'ja')['target_rate'], 300)
        self.assertTrue(all('answer' not in question for question in run['questions']))
        result = fluency.submit_speed_read(self.conn, run['passage_id'], 0, [0, 1])
        self.assertEqual(result['rate_per_min'], round(60 * run['unit_count'] / 5, 1))
        self.assertEqual(result['comprehension'], 1)
        self.assertTrue(result['beat_baseline'])
        fluency.submit_speed_read(self.conn, run['passage_id'], 60, [0, 1])
        next_run = fluency.start_speed_read(self.conn, 'en')
        self.assertNotEqual(next_run['passage_id'], run['passage_id'])
        self.assertEqual(next_run['genre'], 'narrative')
        narrative = fluency.submit_speed_read(self.conn, next_run['passage_id'], 30, [1, 2])
        self.assertEqual(narrative['target_rate'], 200)
        third = fluency.start_speed_read(self.conn, 'en')
        self.assertEqual(third['target_rate'], 200)
        third_result = fluency.submit_speed_read(self.conn, third['passage_id'], 60, [2, 0])
        expected = round((result['rate_per_min'] + third_result['rate_per_min']) / 2, 1)
        graded = fluency.submit_speed_read(self.conn, run['passage_id'], 5, [0, 0], repeated=True)
        self.assertEqual(graded['target_rate'], expected)
        self.assertEqual(graded['comprehension'], 0.5)
        self.assertFalse(graded['beat_baseline'])
        self.assertEqual([row[0] for row in self.conn.execute(
            "SELECT repeated FROM fluency_samples WHERE mode = 'read' ORDER BY id")], [0, 1, 0, 0, 1])

    def test_listening_replays_and_captions_never_enter_clean_median(self):
        run = fluency.start_narrow_listen(self.conn, 'ja')
        ident = run['clip_id']
        self.assertEqual(len(run['questions']), 2)
        self.assertTrue(all('answer' not in item for item in run['questions']))
        with patch.object(fluency.lesson, 'synthesize', return_value=b'RIFF') as synthesize:
            self.assertEqual(fluency.narrow_listen_audio(self.conn, ident), b'RIFF')
        self.assertEqual(synthesize.call_args.args[0], 'ja')
        self.assertEqual([line['who'] for line in synthesize.call_args.args[1]], ['A', 'B', 'A'])

        first = fluency.submit_narrow_listen(self.conn, ident, 30, [0, 1])
        replay = fluency.submit_narrow_listen(self.conn, ident, 5, [0, 1], replays=1)
        caption = fluency.submit_narrow_listen(self.conn, ident, 10, [0, 1], used_captions=True)
        self.assertTrue(first['clean_pass'])
        self.assertEqual(first['first_pass_comprehension'], 1)
        for result in (replay, caption):
            self.assertEqual(result['comprehension'], 1)
            self.assertFalse(result['clean_pass'])
            self.assertIsNone(result['first_pass_comprehension'])
        overview = fluency.overview(self.conn, 'ja')
        self.assertEqual(overview['medians']['listen'], first['rate_per_min'])
        self.assertTrue(overview['latest_samples']['listen']['meta']['used_captions'])
        self.assertEqual([row[0] for row in self.conn.execute(
            "SELECT repeated FROM fluency_samples WHERE mode = 'listen' ORDER BY id")], [0, 1, 0])

    def test_freewriting_uses_different_units_and_prior_personal_rates(self):
        for language, text, units in [('en', 'I goed home!', 3), ('ja', '雨。　家に行く！', 5)]:
            with self.subTest(language=language):
                first = fluency.start_freewrite(self.conn, language)
                self.assertEqual(first['limit_seconds'], 600)
                result = fluency.submit_freewrite(self.conn, first['prompt_id'], text, 60)
                self.assertEqual((result['units'], result['rate_per_min']), (units, units))
                self.assertIsNone(result['target_rate'])
                self.assertFalse(result['beat_baseline'])
                self.assertIn('after', result['note'])
                second = fluency.start_freewrite(self.conn, language)
                self.assertNotEqual(second['prompt_id'], first['prompt_id'])
                self.assertEqual(second['target_rate'], units)
                result = fluency.submit_freewrite(self.conn, second['prompt_id'], text, 30)
                self.assertTrue(result['beat_baseline'])

    def test_speaking_rounds_and_time_ledger(self):
        run = fluency.start_432(self.conn, 'en')
        self.assertEqual(run['round_limits'], [240, 180, 120])
        self.assertEqual(len(run['facts']), 3)
        rounds = [
            {'limit_seconds': 240, 'active_seconds': 240, 'words_or_chars': 160, 'facts_covered': 3},
            {'limit_seconds': 180, 'active_seconds': 180, 'words_or_chars': 150, 'facts_covered': 3},
            {'limit_seconds': 120, 'active_seconds': 120, 'words_or_chars': 120, 'facts_covered': 2},
        ]
        with self.assertRaises(ValueError):
            fluency.submit_432(self.conn, run['prompt_id'], list(reversed(rounds)))
        result = fluency.submit_432(self.conn, run['prompt_id'], rounds)
        self.assertEqual([entry['rate_per_min'] for entry in result['rounds']], [40, 50, 60])
        self.assertEqual(result['fluency_gain'], 20)
        self.assertEqual(result['active_seconds'], 540)
        self.assertEqual([tuple(row) for row in self.conn.execute(
            'SELECT strand, activity, active_seconds FROM study_phases')], [('fluency', 'speak_432', 540)])
        self.assertEqual([row[0] for row in self.conn.execute(
            "SELECT repeated FROM fluency_samples WHERE mode = 'speak' ORDER BY id")], [0, 1, 1])
        overview = fluency.overview(self.conn, 'en')
        self.assertEqual(overview['fluency_minutes_7d'], 9)
        self.assertEqual(overview['medians'], {'read': None, 'listen': None, 'write': None, 'speak': 40})
        self.assertEqual(overview['latest_samples']['speak']['rate_per_min'], 60)

    def test_overview_uses_phase_time_and_excludes_old_or_other_language_sessions(self):
        instant = fluency.clock.now()
        with patch.object(fluency.clock, 'now', return_value=instant - timedelta(days=8)):
            old = fluency.start_freewrite(self.conn, 'en')
            fluency.submit_freewrite(self.conn, old['prompt_id'], 'Yesterday I worked.', 600)
        read = fluency.start_speed_read(self.conn, 'en')
        fluency.submit_speed_read(self.conn, read['passage_id'], 60, [0, 1])
        listen = fluency.start_narrow_listen(self.conn, 'en')
        fluency.submit_narrow_listen(self.conn, listen['clip_id'], 60, [0, 1], replays=2)
        write = fluency.start_freewrite(self.conn, 'en')
        fluency.submit_freewrite(self.conn, write['prompt_id'], 'Today I played.', 120)
        speak = fluency.start_432(self.conn, 'en')
        fluency.submit_432(self.conn, speak['prompt_id'], [
            {'limit_seconds': limit, 'active_seconds': 60, 'transcript': 'A short story.',
             'facts_covered': 1} for limit in speak['round_limits']
        ])
        other = fluency.start_freewrite(self.conn, 'ja')
        fluency.submit_freewrite(self.conn, other['prompt_id'], '今日は雨です', 600)
        chart = fluency.overview(self.conn, 'en')
        self.assertEqual(chart['minutes_by_mode'], {'read': 1, 'listen': 1, 'write': 2, 'speak': 3})
        self.assertEqual(chart['fluency_minutes_7d'], 7)
        self.assertEqual({mode for mode, sample in chart['latest_samples'].items() if sample},
                         {'read', 'listen', 'write', 'speak'})

    def test_finished_easy_material_reuses_existing_audio_and_questions(self):
        text = 'Tara took the bus. She wanted to go to the store.'
        questions = [
            {'question': 'Where did she go?', 'options': ['A store', 'A park'], 'answer': 0, 'skill': 'summary'},
            {'question': 'How did she get there?', 'options': ['By bus', 'On foot'], 'answer': 0, 'skill': 'detail'},
        ]
        data = {'items': [{**question, 'paragraph': text} for question in questions]}
        for ident in ('finished-reading', 'unfinished-reading'):
            self.conn.execute('INSERT INTO reading_exercises (id, language, title, payload_json) VALUES (?, ?, ?, ?)',
                              (ident, 'en', 'A bus ride', json.dumps(data)))
        store.record_event(self.conn, 'reading', 'en', 'finished-reading', {'lookups': 0, 'correct': 2, 'total': 2})
        item = fluency.start_speed_read(self.conn, 'en')
        self.assertEqual(item['passage_id'], 'en:read:history:finished-reading')
        self.assertEqual(item['text'], text)
        self.assertEqual(fluency.submit_speed_read(self.conn, item['passage_id'], 30, [0, 0])['comprehension'], 1)

        saved = {'exercise': {'title': 'A bus ride', 'script': [{'speaker': 'A', 'text': text}],
                              'questions': [{'prompt': q['question'], 'choices': q['options'],
                                             'answer': q['answer'], 'skill': q['skill']} for q in questions]}}
        for ident, level, finished in [('done', 'foundation', True), ('new', 'foundation', False),
                                       ('hard', 'challenge', True)]:
            at = '2026-01-01 10:00:00'
            self.conn.execute("""INSERT INTO listening_sessions (id, language, version, metadata_json, payload_json,
                                audio, reserved_bytes, created_at, graded_at, receipt_json)
                                VALUES (?, 'en', 1, ?, ?, ?, 500, ?, ?, ?)""",
                              (ident, json.dumps({'difficulty': level}), json.dumps(saved), b'RIFFsaved',
                               at, at if finished else None, '{}' if finished else None))
        item = fluency.start_narrow_listen(self.conn, 'en')
        self.assertEqual(item['clip_id'], 'en:listen:history:done')
        with patch.object(fluency.lesson, 'synthesize') as synthesize:
            self.assertEqual(fluency.narrow_listen_audio(self.conn, item['clip_id']), b'RIFFsaved')
            synthesize.assert_not_called()

    def test_fluency_phase_failure_rolls_back_sample_and_can_retry(self):
        run = fluency.start_speed_read(self.conn, 'en')
        with patch.object(fluency, 'record_phase', side_effect=RuntimeError('phase write failed')):
            with self.assertRaisesRegex(RuntimeError, 'phase write failed'):
                fluency.submit_speed_read(self.conn, run['passage_id'], 30, [0, 1])
        self.assertEqual(self.conn.execute('SELECT count(*) FROM fluency_samples').fetchone()[0], 0)
        self.assertEqual(fluency.submit_speed_read(self.conn, run['passage_id'], 30, [0, 1])['comprehension'], 1)
        self.assertEqual(self.conn.execute('SELECT repeated FROM fluency_samples').fetchone()[0], 0)


class Diagnostic9Tests(DatabaseTest):
    def complete_answers(self, run):
        bank = self.payload(run['run_id'])['blocks']
        return {
            'lextale': [item['answer'] for item in bank['lextale']],
            'ctest_cloze': [item['accept'][0] for item in bank['ctest_cloze']],
            'listen_split': [{'audio': item['answer'], 'written': item['meaning_answer']}
                             for item in bank['listen_split']],
            'short_produce': {'text': PRODUCTION[run['language']]},
            'elapsed_seconds': 529,
        }

    def test_full_four_block_reports_for_both_languages(self):
        for language in ('en', 'ja'):
            with self.subTest(language=language):
                track = f'{language}-everyday'
                run = diagnostic.start(self.conn, language, track)
                self.assertEqual(run['course_id'], track)
                self.assertEqual(run['budget_seconds'], 540)
                self.assertEqual([block['budget_seconds'] for block in run['blocks'].values()], [120, 120, 180, 120])
                self.assertEqual([len(block['items']) for block in list(run['blocks'].values())[:3]], [12, 6, 3])
                for key in ('"answer"', '"accept"', '"meaning_answer"', '"lines"', '"slots"'):
                    self.assertNotIn(key, json.dumps(run['blocks']))
                if language == 'ja':
                    self.assertTrue(all(item['reading'] for item in run['blocks']['lextale']['items']))
                else:
                    self.assertTrue(run['blocks']['ctest_cloze']['text'].startswith(
                        'Our town opened a new library last spring.'))
                result = diagnostic.submit(self.conn, run['run_id'], self.complete_answers(run))
                self.assertEqual(result['elapsed_seconds'], 529)
                self.assertEqual(result['unknown_blocks'], [])
                self.assertTrue(all(block['accuracy'] == 1 for block in result['blocks'].values()))
                self.assertEqual(result['blocks']['short_produce']['facts_verified'], 2)
                self.assertTrue(result['blocks']['short_produce']['register_ok'])
                self.assertEqual(result['recommended_difficulty'], 'challenge')
                self.assertEqual(result['weak_skills'], [])
                self.assertEqual(set(result['modalities']), {'reading', 'listening', 'writing', 'vocab_grammar'})
                self.assertTrue(all(modality['theta'] > 0 for modality in result['modalities'].values()))
                self.assertEqual(profile.get_profile(self.conn, language)['goal_exam'], track)
                self.assertEqual(diagnostic.latest(self.conn, language), result)
                self.assertEqual(self.conn.execute('SELECT count(*) FROM skill_opportunities WHERE language = ?',
                                                   (language,)).fetchone()[0], 27)

    def test_partial_timeout_uses_balanced_accuracy_and_leaves_unknown_dimensions(self):
        run = diagnostic.start(self.conn, 'en')
        result = diagnostic.submit(self.conn, run['run_id'], {'lextale': [True] * 12, 'elapsed_seconds': 550})
        block = result['blocks']['lextale']
        self.assertEqual((block['hit_rate'], block['correct_rejection_rate'], block['balanced_accuracy']), (1, 0, 0.5))
        self.assertEqual(result['unknown_blocks'], ['ctest_cloze', 'listen_split', 'short_produce'])
        self.assertEqual(result['modalities']['listening']['status'], 'unknown')
        self.assertIsNone(result['modalities']['reading']['theta'])
        self.assertEqual(result['modalities']['vocab_grammar']['accuracy'], 0.5)
        self.assertEqual(result['recommended_difficulty'], 'intermediate')
        self.assertEqual(result['elapsed_seconds'], 540)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM learner_ability').fetchone()[0], 1)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM course_mistakes').fetchone()[0], 4)
        self.assertEqual(tuple(self.conn.execute('SELECT strand, activity, active_seconds FROM study_phases').fetchone()),
                         ('form', 'diagnostic', 540))
        self.assertEqual(self.conn.execute('SELECT kind FROM study_events').fetchone()[0], 'diagnostic')

    def test_japanese_cloze_uses_an_authored_reading_when_available(self):
        run = diagnostic.start(self.conn, 'ja', 'n1')
        item = self.payload(run['run_id'])['blocks']['ctest_cloze'][-1]
        self.assertEqual(item['skill_id'], 'ja.f.kanji_reading')
        self.assertTrue(item['lesson_id'].startswith('vocab-reading'))
        self.assertIn('ひらがな', run['blocks']['ctest_cloze']['items'][-1]['stem'])
        result = diagnostic.submit(self.conn, run['run_id'], {
            'ctest_cloze': [None, None, None, None, '待たせられました', item['accept'][0]],
        })
        self.assertEqual(result['blocks']['ctest_cloze']['correct'], 2)
        self.assertEqual(result['blocks']['ctest_cloze']['sampled'], 2)

    def test_split_cause_and_single_placement_observation_use_no_learning_transition(self):
        for language, kc in [('en', 'en.f.phonology_stress'), ('ja', 'ja.f.mora_duration')]:
            with self.subTest(language=language):
                run = diagnostic.start(self.conn, language)
                bank = self.payload(run['run_id'])['blocks']['listen_split']
                wrong = (bank[0]['answer'] + 1) % len(bank[0]['options'])
                result = diagnostic.submit(self.conn, run['run_id'], {
                    'listen_split': [{'audio': wrong, 'written': bank[0]['meaning_answer']}],
                })
                self.assertEqual(result['blocks']['listen_split']['audio_accuracy'], 0)
                self.assertEqual(result['blocks']['listen_split']['written_accuracy'], 1)
                self.assertEqual(result['error_signals'][0]['bucket'], 'phonology_decoding')
                self.assertIn(kc, result['weak_skills'])
                node = next(node for node in diagnostic._curriculum(language)['nodes'] if node['id'] == kc)
                p = node['bkt']
                q = p['L0'] * (1 - p['s']) + (1 - p['L0']) * p['G_rec']
                h = p['L0'] * p['s'] / (1 - q)
                state = self.conn.execute('SELECT mastery, opportunities, independent_ok FROM skill_mastery '
                                          'WHERE language = ? AND skill_id = ?', (language, kc)).fetchone()
                self.assertEqual(tuple(state), (round(h, 4), 1, 0))
                theta = round(-1 / (1 + math.exp(node['anchor_b'])), 4)
                ability = self.conn.execute("SELECT theta, n FROM learner_ability WHERE modality = 'listening' "
                                            'AND language = ?', (language,)).fetchone()
                self.assertEqual(tuple(ability), (theta, 1))
                self.assertIsNone(self.conn.execute("SELECT 1 FROM learner_ability WHERE modality='writing'").fetchone())
                error = self.conn.execute("SELECT error_bucket FROM skill_opportunities WHERE skill_id = ?", (kc,)).fetchone()
                self.assertEqual(error[0], 'phonology_decoding')
                with self.assertRaises(HTTPException) as duplicate:
                    diagnostic.submit(self.conn, run['run_id'], {})
                self.assertEqual(duplicate.exception.status_code, 409)
                self.assertEqual(self.conn.execute('SELECT count(*) FROM skill_opportunities WHERE language = ?',
                                                   (language,)).fetchone()[0], 2)

    def test_both_listening_checks_wrong_and_audio_without_written(self):
        run = diagnostic.start(self.conn, 'en')
        bank = self.payload(run['run_id'])['blocks']['listen_split']
        result = diagnostic.submit(self.conn, run['run_id'], {'listen_split': [
            {'audio': (bank[0]['answer'] + 1) % 3},
            {'audio': (bank[1]['answer'] + 1) % 3, 'written': (bank[1]['meaning_answer'] + 1) % 3},
            {'audio': bank[2]['answer']},
        ]})
        items = result['blocks']['listen_split']['items']
        self.assertIsNone(items[0]['written_ok'])
        self.assertIsNone(items[0]['error_signal'])
        self.assertEqual(items[1]['error_signal'], 'lexical_gap')
        self.assertTrue(items[2]['audio_ok'])
        self.assertEqual([signal['bucket'] for signal in result['error_signals']], ['lexical_gap'])
        decoding = self.conn.execute("SELECT mastery FROM skill_mastery WHERE skill_id='en.f.phonology_stress'").fetchone()
        self.assertEqual(decoding[0], round(0.3 * 0.9 / (0.3 * 0.9 + 0.7 * 0.25), 4))

    def test_cloze_and_production_diagnose_distinct_skills_and_skip_mapped_units(self):
        run = diagnostic.start(self.conn, 'en')
        bank = self.payload(run['run_id'])
        answers = self.complete_answers(run)
        answers['ctest_cloze'][0] = 'at'
        answers['short_produce'] = {'text': 'Move our appointment to Thursday at 3 pm.'}
        result = diagnostic.submit(self.conn, run['run_id'], answers)
        self.assertEqual(result['blocks']['ctest_cloze']['accuracy'], 0.833)
        self.assertEqual(result['blocks']['short_produce']['facts_verified'], 1)
        self.assertFalse(result['blocks']['short_produce']['register_ok'])
        self.assertIn('morphology_syntax', result['weak_skills'])
        self.assertIn('pragmatics_register', result['weak_skills'])
        self.assertTrue(set(bank['overview_units']) <= set(result['skipped_units']))
        self.assertTrue(set(result['skipped_units']) - set(bank['overview_units']))
        mistake = json.loads(self.conn.execute("SELECT payload_json FROM course_mistakes").fetchone()[0])
        self.assertEqual((mistake['question_type'], mistake['accept']), ('blank', ['e', 'the']))

    def test_structured_failure_is_atomic_retryable_and_empty_block_is_unknown(self):
        run = diagnostic.start(self.conn, 'en')
        answers = {'lextale': [True, False], 'elapsed_seconds': 120}
        with patch.object(profile, 'save_profile', side_effect=RuntimeError('profile write failed')):
            with self.assertRaisesRegex(RuntimeError, 'profile write failed'):
                diagnostic.submit(self.conn, run['run_id'], answers)
        for table in ('skill_opportunities', 'skill_mastery', 'learner_ability', 'study_phases', 'study_events'):
            self.assertEqual(self.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 0)
        self.emit.assert_not_called()
        result = diagnostic.submit(self.conn, run['run_id'], answers)
        self.assertEqual(result['blocks']['lextale']['balanced_accuracy'], 1)
        run = diagnostic.start(self.conn, 'ja')
        result = diagnostic.submit(self.conn, run['run_id'], {'elapsed_seconds': 540})
        self.assertEqual(result['unknown_blocks'], list(diagnostic.BUDGETS))
        self.assertIsNone(result['accuracy'])


class P2APITests(DatabaseTest):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(diagnostic_api, 'get_conn', self.connect))
        self.enterContext(patch.object(fluency_api, 'get_conn', self.connect))
        app = FastAPI()
        app.include_router(diagnostic_api.router, prefix='/api')
        self.client = self.enterContext(TestClient(app))

    def test_all_fluency_routes_check_same_origin(self):
        paths = [('GET', 'overview?language=en'), ('GET', 'narrow-listen/en:listen:1/audio')]
        paths += [('POST', f'{routine}/{action}') for routine in ('speed-read', 'narrow-listen', 'freewrite', 'speak-432')
                  for action in ('start', 'submit')]
        for method, path in paths:
            with self.subTest(path=path):
                resp = self.client.request(method, '/api/fluency/' + path, headers={'Origin': 'https://elsewhere.example'})
                self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.client.get('/api/fluency/overview?language=en',
                                         headers={'Origin': 'http://testserver'}).status_code, 200)

    def test_fluency_router_round_trip_and_input_validation(self):
        path = '/api/fluency/'
        for route, id_key, data in [
            ('speed-read', 'passage_id', {'active_seconds': 45, 'answers': [0, 1]}),
            ('narrow-listen', 'clip_id', {'active_seconds': 30, 'answers': [0, 1], 'replays': 2}),
            ('freewrite', 'prompt_id', {'active_seconds': 45, 'text': 'Today I went to the market.'}),
            ('speak-432', 'prompt_id', {'rounds': [{'limit_seconds': limit, 'active_seconds': limit,
                                                   'words_or_chars': 55, 'facts_covered': 3}
                                                  for limit in (240, 180, 120)]}),
        ]:
            with self.subTest(route=route):
                start = self.client.post(path + route + '/start', json={'language': 'EN'})
                self.assertEqual(start.status_code, 200)
                item = start.json()
                if route == 'narrow-listen':
                    with patch.object(fluency.lesson, 'synthesize', return_value=b'RIFFwave'):
                        response = self.client.get(item['audio_url'])
                    self.assertEqual((response.status_code, response.headers['content-type'], response.content),
                                     (200, 'audio/wav', b'RIFFwave'))
                submit = self.client.post(path + route + '/submit', json={id_key: item[id_key], **data})
                self.assertEqual(submit.status_code, 200, submit.text)
        invalid = self.client.post(path + 'speed-read/submit', json={
            'passage_id': 'en:read:1', 'active_seconds': -1, 'answers': [0, 1],
        })
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(self.client.get(path + 'narrow-listen/bad/audio').status_code, 404)
        self.assertEqual(sum(sample is not None for sample in
                             self.client.get(path + 'overview?language=en').json()['latest_samples'].values()), 4)

    def test_diagnostic_audio_and_structured_api_start_submit_latest(self):
        run = self.client.post('/api/diagnostic/start', json={'language': 'ja'}).json()
        url = run['blocks']['listen_split']['items'][0]['audio_url']
        self.assertEqual(self.client.get(url, headers={'Sec-Fetch-Site': 'cross-site'}).status_code, 403)
        with patch.object(diagnostic.lesson, 'synthesize', return_value=b'RIFFplacement') as synthesize:
            resp = self.client.get(url)
        self.assertEqual((resp.status_code, resp.headers['content-type'], resp.content), (200, 'audio/wav', b'RIFFplacement'))
        self.assertEqual(synthesize.call_args.args[0], 'ja')
        self.assertEqual(self.client.get(url.rsplit('/', 1)[0] + '/3').status_code, 404)
        path = '/api/diagnostic/submit'
        self.assertEqual(self.client.post(path, json={
            'run_id': run['run_id'], 'answers': {'listen_split': [{'audio': 100}]},
        }).status_code, 422)
        response = self.client.post(path, json={
            'run_id': run['run_id'], 'answers': {'short_produce': {'text': PRODUCTION['ja']}},
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['blocks']['short_produce']['accuracy'], 1)
        self.assertEqual(self.client.get('/api/diagnostic/latest?language=ja').json()['latest'], response.json())


if __name__ == '__main__':
    unittest.main()
