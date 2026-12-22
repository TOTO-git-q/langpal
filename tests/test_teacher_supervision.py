"""Offline tests for Ame's study recommendation and hook integration."""
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

try:
    from course_support import DatabaseFixture
    import test_lore as chat_fixture
except ImportError:  # python -m unittest tests.test_teacher_supervision
    from tests.course_support import DatabaseFixture
    from tests import test_lore as chat_fixture

from app.services import actions, clock, course, hooks, teacher_brief
from app.services.hooks import builtin, store as hook_store
from app.services.learning.store import record_event
from app.services.situation import Situation, check


class BriefTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.conn = self.connect()
        self.addCleanup(self.conn.close)

    def setting(self, key, value):
        self.conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))

    def placed(self, **extra):
        self.setting('learner_profile:ja', json.dumps({'diagnostic_completed_at': clock.stamp(), **extra}))

    def daily_steps(self, steps, *, language='ja', day=None):
        self.conn.execute("""CREATE TABLE IF NOT EXISTS daily_sessions (
                         date TEXT, language TEXT, steps_json TEXT, PRIMARY KEY (date, language))""")
        self.conn.execute("INSERT OR REPLACE INTO daily_sessions VALUES (?, ?, ?)",
                          (day or clock.today(), language, json.dumps(steps)))

    def activity(self, kind='reading', *, age=timedelta(), language='ja', data=None):
        record_event(self.conn, kind, language, data=data, at=clock.stamp(self.now - age))

    def brief_lines(self):
        lines = teacher_brief.prompt_block(self.conn, 'ja', self.now).splitlines()
        self.assertEqual(len(lines), 5)
        self.assertTrue(lines[1].startswith('【学习进度】'))
        self.assertTrue(lines[2].startswith('【此刻唯一推荐动作】'))
        self.assertTrue(lines[4].startswith('【防跑偏死规则】'))
        return lines

    def test_off_returns_exact_legacy_brief_for_active_or_inactive_course(self):
        self.setting('teacher_supervision_mode', 'off')
        with patch.object(teacher_brief, 'snapshot', side_effect=AssertionError('off ran supervision')):
            for language in ('ja', 'zz'):
                with self.subTest(language=language):
                    expected = course.brief(self.conn, language, self.now)
                    self.assertEqual(teacher_brief.prompt_block(self.conn, language, self.now), expected)

    def test_diagnostic_precedes_open_lesson_and_completed_day(self):
        self.setting('teacher_supervision_mode', 'unknown')
        self.daily_steps([{'kind': 'reading', 'done': True}])
        for kind in ('chat', 'daily_complete', 'reading', 'listening'):
            self.activity(kind, age=timedelta(days=2))
        self.activity('dictation', language='en')
        running = {'id': 1, 'lesson_id': 'unit-1', 'title': '正在上的课', 'ended': False, 'language': 'ja'}
        with patch.object(course.lesson, 'current', return_value=running):
            snapshot = teacher_brief.snapshot(self.conn, 'ja', self.now)
            lines = self.brief_lines()
            self.assertEqual(snapshot['real_study_count'], 2)
            self.assertTrue(snapshot['all_done'])
            self.assertEqual(snapshot['running_lesson']['title'], running['title'])
            self.assertEqual(snapshot['next_move'], {'move': 'diagnostic', 'action': '[do:diagnostic]',
                                                     'minutes': 5, 'title': '5 分钟水平摸底'})
            self.assertEqual(lines[2], '【此刻唯一推荐动作】开始「5 分钟水平摸底」：[do:diagnostic]')
            self.assertIn('只顾着摸鱼', lines[3])

            self.activity('dictation')
            snapshot = teacher_brief.snapshot(self.conn, 'ja', self.now)
            self.assertFalse(snapshot['needs_diagnostic'])
            self.assertEqual(snapshot['next_move'], {'move': 'resume_lesson', 'action': '[do:open course]',
                                                     'minutes': 5, 'title': running['title']})
            self.assertEqual(self.brief_lines()[2], '【此刻唯一推荐动作】继续「正在上的课」（约 5 分钟）：[do:open course]')

    def test_completed_day_celebrates_in_both_supervision_modes(self):
        self.placed()
        self.daily_steps([{'kind': 'review', 'done': True}, {'kind': 'reading', 'done': True}])
        for mode in ('gentle', 'ame'):
            with self.subTest(mode=mode):
                self.setting('teacher_supervision_mode', mode)
                snap = teacher_brief.snapshot(self.conn, 'ja', self.now)
                self.assertIsNone(snap['next_step'])
                self.assertEqual(snap['next_move'], {'move': 'celebrate_done', 'action': '', 'minutes': 0, 'title': ''})
                lines = self.brief_lines()
                self.assertIn('今天完成 2/2 步', lines[1])
                self.assertNotIn('[do:', lines[2])
                self.assertEqual(lines[3], '【今日已完成】今天的学习已经全做完了，不用再催学，按你平时性格夸他或陪他聊就行。')

    def test_saved_daily_step_and_gentle_and_ame_tones(self):
        self.placed(weak_skills=['听力'], daily_minutes=15, goal_exam='N1', skip_overviews=True, skipped_units=['u1'])
        self.activity()
        pending = {'kind': 'listening', 'title': '听短对话', 'subtitle': '抓住主旨', 'minutes': 7, 'action': '[do:listen]'}
        wrong_steps = [{'kind': 'review', 'done': True}]
        self.daily_steps(wrong_steps, language='en')
        self.daily_steps(wrong_steps, day=(self.now.date() - timedelta(days=1)).isoformat())
        self.daily_steps([pending, {'kind': 'reading'}])
        snapshot = teacher_brief.snapshot(self.conn, 'ja', self.now)
        self.assertEqual(snapshot['next_step'], pending)
        self.assertEqual(snapshot['next_move'], dict(move='daily_step', action='[do:daily]', minutes=7,
                                                     title='听短对话', subtitle='抓住主旨'))
        self.assertEqual(snapshot['profile']['skipped_units'], ['u1'])
        self.assertIn('今天他还没开张', self.brief_lines()[3])

        self.daily_steps([{'kind': 'reading', 'done': True}, pending])
        lines = self.brief_lines()
        self.assertIn('今天完成 1/2 步；上次正式学习：不到一天前。薄弱项：听力。', lines[1])
        self.assertEqual(lines[2], '【此刻唯一推荐动作】开始「听短对话」（约 7 分钟），抓住主旨：[do:daily]')
        self.assertEqual(lines[3], '【糖糖督学模式】他今天已经学了一半，顺势用你的口吻催他把上面那最后一步收尾。')

        self.setting('teacher_supervision_mode', 'gentle')
        lines = self.brief_lines()
        self.assertEqual(lines[3], '【温柔领航】平时自然聊；只要他问该学什么、说想学或拿不定主意，就推荐上面那唯一一步。')

    def test_legacy_today_is_usable_without_daily_sessions_or_course(self):
        snap = teacher_brief.snapshot(self.conn, 'zz', self.now)
        self.assertTrue(snap['needs_diagnostic'])
        self.assertFalse(snap['all_done'])
        self.assertEqual(snap['next_step']['kind'], 'reading')  # No cards exist for review.
        self.assertEqual(snap['next_move']['move'], 'daily_step')
        block = teacher_brief.prompt_block(self.conn, 'zz', self.now)
        self.assertTrue(block.startswith('【他的学习目标】当前语言：zz\n'))
        self.assertIn('上次正式学习：从未学过。', block)

    def test_advice_precedes_profile_and_recent_mistakes_are_bounded(self):
        self.placed(weak_skills=['听力'])
        self.activity(data={'items': [{'type': 'inference', 'correct': False}] * 8})
        from app.services.learning import store as learning_store
        learning_store.sync(self.conn)
        for idx, (age, language, question) in enumerate([(25, 'ja', '错题太旧'), (2, 'ja', '上一道题'), (1, 'ja', '最近\n ' + '题' * 100),
                                                         (0, 'en', '其他语言'), (-1, 'ja', '未来错题')]):
            self.conn.execute(
                """INSERT INTO course_mistakes (id, kind, language, course_id, lesson_id, point_id, run_id, payload_json, created_at)
                   VALUES (?, 'course_q', ?, 'n1', 'u1', 'p1', ?, ?, ?)""",
                (f'm:{idx}', language, idx + 1, json.dumps({'lesson_title': 'L1', 'question_type': 'choice',
                 'question': question, 'options': ['a', 'b'], 'answer': 0, 'why': ''}, ensure_ascii=False),
                 clock.stamp(self.now - timedelta(hours=age))))
        snap = teacher_brief.snapshot(self.conn, 'ja', self.now)
        self.assertEqual(snap['weakest_label'], '推断')
        self.assertEqual(len(snap['recent_mistake']), 80)
        self.assertTrue(snap['recent_mistake'].startswith('最近 题'))
        self.assertIn('薄弱项：推断。最近错题：最近 题', self.brief_lines()[1])

    def test_situation_fields_compute_with_study_activity_and_progress(self):
        person = {'language': 'ja'}
        fresh = Situation(self.conn, person)
        self.assertEqual([fresh.get(f) for f in ('study_idle_days', 'today_done', 'supervision_mode')], [999, 0, 'ame'])
        self.activity('review', age=timedelta(days=3, hours=23))
        self.daily_steps([{'kind': 'reading', 'done': True}])
        self.setting('teacher_supervision_mode', 'gentle')
        done = Situation(self.conn, person)
        self.assertEqual([done.get(f) for f in ('study_idle_days', 'today_done', 'supervision_mode')], [3, 1, 'gentle'])
        nudge = next(spec for spec in builtin.BUILTINS if spec['builtin'] == 'slacking_nudge')
        self.assertFalse(check(nudge['conditions'], done))

    def test_idle_uses_newest_formal_activity_across_all_sources(self):
        def idle():
            return teacher_brief.study_idle_days(self.conn, 'ja', self.now)

        self.activity(age=timedelta(days=5))
        self.activity('chat', age=timedelta(days=1))
        self.activity('daily_complete', age=timedelta(days=4))
        self.activity(language='en')
        self.assertEqual(idle(), 4)
        card = self.conn.execute("INSERT INTO review_cards (kind, language, ref_table, ref_id) "
                                 "VALUES ('vocab', 'ja', 'vocab_entries', '1')").lastrowid
        for days, weak in [(3, 0), (0, 1)]:
            self.conn.execute('INSERT INTO review_log (card_id, at, rating, weak) VALUES (?, ?, 3, ?)',
                              (card, clock.stamp(self.now - timedelta(days=days)), weak))
        self.assertEqual(idle(), 3)
        for days, outcome in [(2, 'finished'), (0, 'stopped')]:
            at = clock.stamp(self.now - timedelta(days=days))
            self.conn.execute("""INSERT INTO course_lessons
                              (language, course_id, lesson_id, kind, started_at, updated_at, ended_at, outcome)
                              VALUES ('ja', 'course', 'lesson', 'reading', ?, ?, ?, ?)""", (at, at, at, outcome))
        self.assertEqual(idle(), 2)
        self.activity('diagnostic', age=-timedelta(hours=1))
        self.assertEqual(idle(), 0)

    def test_idle_tolerates_independent_missing_tables(self):
        with closing(sqlite3.connect(':memory:')) as conn:
            self.assertIsNone(teacher_brief.study_idle_days(conn, 'ja', self.now))
            conn.execute('CREATE TABLE course_lessons (language TEXT, outcome TEXT, ended_at TEXT)')
            conn.execute("INSERT INTO course_lessons VALUES ('ja', 'finished', ?)",
                         (clock.stamp(self.now - timedelta(days=2)),))
            self.assertEqual(teacher_brief.study_idle_days(conn, 'ja', self.now), 2)


class ActionsTests(unittest.TestCase):
    def test_study_tags_are_argumentless_and_standalone(self):
        reply = '开始吧\n[do:daily extra]\n[do:daily]\n[do:diagnostic]\n[do:diagnostic extra]'
        self.assertEqual(actions.extract(reply, languages={'ja'}, formats={}),
                         ('开始吧\n', [{'name': 'daily', 'arg': None}, {'name': 'diagnostic', 'arg': None}]))

    def test_prompt_lists_actions_and_exempts_learning_intent_only_in_supervision(self):
        for mode in ('off', 'gentle', 'ame'):
            with self.subTest(mode=mode):
                prompt = actions.prompt_block('ja', {'ja': '日本語'}, {}, 'brief', supervision_mode=mode)
                lines = prompt.splitlines()
                lesson = next(i for i, line in enumerate(lines) if line.startswith('[do:lesson]'))
                self.assertEqual(lines[lesson + 1:lesson + 3], [
                    '[do:daily] 直接打开并开始今天的领学下一步（他说「开始学」「不知道学什么」「好吧」「随便安排」时就用这个）',
                    '[do:diagnostic] 开始 5 分钟水平摸底测试',
                ])
                self.assertEqual('不用等他指定要做什么' in prompt, mode != 'off')
                self.assertIn('绝不替他换页面', prompt)


class ChatAndHookTests(chat_fixture.Base):
    def setUp(self):
        super().setUp()
        self.chat_setup()

    def test_plain_lead_chat_gets_the_brief_and_emits_the_daily_action(self):
        self.claude.replies = [chat_fixture.JA_REPLY + '\n[do:daily]']
        events = self.run_turn('不知道学什么')
        self.assertEqual(events[-1][0], 'done', events)
        self.assertEqual([data['name'] for event, data in events if event == 'action'], ['daily'])
        prompt = self.claude.calls[0]['user']
        self.assertIn('【此刻唯一推荐动作】', prompt)
        self.assertIn('【糖糖督学模式】', prompt)
        self.assertNotIn('【他现在在哪】', prompt)

    def test_supervision_events_and_builtins_are_registered_and_fire_once(self):
        self.assertEqual(hooks.EVENTS['study.daily_completed'],
                         ('完成今日领学', [('steps', '完成步数', 'number'), ('language', '语言', 'text')], 'backend'))
        self.assertEqual(hooks.EVENTS['study.diagnostic_completed'],
                         ('完成入学摸底', [('accuracy', '正确率（百分数）', 'number'), ('language', '语言', 'text')], 'backend'))
        with closing(self.connect()) as conn, conn:
            hook_store.ensure_builtins(conn)
            rules = {rule.builtin: rule for rule in hook_store.list_rules(conn)}
        nudge, done = rules['slacking_nudge'], rules['daily_done']
        self.assertEqual((nudge.event, nudge.once_per, nudge.actions[0].turns), ('chat.open', 'day', 1))
        self.assertEqual((done.event, done.once_per), ('study.daily_completed', 'day'))
        self.assertEqual(hooks.emit('chat.open', 5), [nudge.id])
        self.assertEqual(hooks.emit('chat.open', 5), [])
        self.assertEqual(hooks.emit('study.daily_completed', payload={'language': 'ja', 'steps': 3}), [done.id])
        self.assertEqual(hooks.emit('study.daily_completed', payload={'language': 'ja', 'steps': 3}), [])
        queue = {kind: json.loads(payload) for kind, payload in self.sql('SELECT kind, payload_json FROM hook_queue')}
        self.assertIn('[do:daily]', queue['inject']['text'])
        self.assertIn('（3 步）', queue['say']['directive'])


if __name__ == '__main__':
    unittest.main()
