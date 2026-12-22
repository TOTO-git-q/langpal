"""Deterministic daily study plans and offline reading selection."""
import json
import sqlite3
from datetime import timedelta

from .. import clock, coach_bridge, course, hooks
from . import cards, fluency, graph, insights, profile, store, tblt, ulm

_BUILTIN_COURSES = {'en': ('toefl-2026', 'ielts'), 'ja': ('n1',)}
_LISTENING_FORMATS = {tag: fmt for fmt, tag in insights.JLPT_LISTENING.items()}


def ensure(conn) -> None:
    conn.execute('''CREATE TABLE IF NOT EXISTS daily_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT NOT NULL,
        language TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        plan_json TEXT NOT NULL,
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        completed_at TEXT,
        UNIQUE (date, language)
    )''')


def _step(ident, kind, title, subtitle, minutes, completed, skipped_ids, action, *, strand, rationale, skill_id=None):
    skipped = ident in skipped_ids and not completed
    return dict(id=ident, kind=kind, title=title, subtitle=subtitle, minutes=minutes,
                done=completed or skipped, skipped=skipped, action=action, strand=strand,
                rationale=rationale, skill_id=skill_id)


def _lesson_candidates(conn, language, now, overview, prof):
    active_id = overview['course']['id']
    course_ids = [active_id]
    if prof.get('blend_everyday', True) and active_id != f'{language}-everyday':
        course_ids.append(f'{language}-everyday')
    skipped_units = set(prof['skipped_units'])
    for course_id in course_ids:
        outline = course.lessons.courses().get(course_id)
        if outline is None:
            continue
        statuses = ({unit['id']: unit['status'] for unit in overview['units']} if course_id == active_id
                    else course.planner.snapshot(conn, outline, now)['units'])
        excluded = skipped_units | course.lessons.holders(outline)
        for section, authored in course.lessons.available(outline):
            if authored.id not in excluded and not authored.id.endswith('-overview'):
                yield (course_id, authored, section.id, statuses.get(authored.id),
                       graph.resolve_lesson_skill(language, authored.id))


def _lesson_target(conn, language, now, overview, prof, dash, saved, finished, skipped_ids):
    candidates = list(_lesson_candidates(conn, language, now, overview, prof))
    active_id = overview['course']['id']
    due = overview['due_units']
    weak = prof['weak_skills']
    pinned_key = saved.get('lesson_course_id', active_id), saved.get('lesson_id')
    pinned = next((item for item in candidates if (item[0], item[1].id) == pinned_key), None)
    due_rationale = '间隔复查与隐式信用巩固'
    frontier = dash['frontier'] if dash else {}
    mastered = {node['id'] for node in dash['nodes'] if node['status'] == 'mastered'} if dash else set()

    def matches(node, *, new=False):
        return next((item for item in candidates if item[4] == node['id']
                     and (not new or (item[3] != 'known' and item[4] not in mastered))), None)

    def pinned_target():
        return (pinned, saved.get('lesson_subtitle') or ('针对你的薄弱项' if pinned[2] in weak else '课程主线下一节'),
                saved.get('lesson_rationale') or '沿课程主线练习下一项尚未掌握的能力')

    if pinned and (pinned_key in finished or 'lesson' in skipped_ids):
        return pinned_target()
    if remediation := frontier.get('remediation'):
        node = remediation[0]
        if target := matches(node):
            return target, '针对你的薄弱项', f'地基回溯补强：先修薄弱前置能力「{node["title"]}」'
    if due:
        target = next((item for item in candidates if item[0] == active_id and item[1].id == due[0]['unit_id']), None)
        if target:
            return target, '间隔复查：巩固之前学过的知识点', due_rationale
    if due_review := frontier.get('due_review'):
        if target := matches(due_review[0]):
            return target, '间隔复查：巩固之前学过的知识点', due_rationale
    if pinned:
        return pinned_target()
    for node in frontier.get('eligible_new', ()):
        if target := matches(node, new=True):
            return target, ('针对你的薄弱项' if target[2] in weak else '课程主线下一节'), f'知识前沿推进：针对「{node["title"]}」'

    priorities = {skill: index for index, skill in enumerate(dict.fromkeys(weak))}
    target = min((item for item in candidates if item[0] == active_id and item[3] != 'known'
                  and item[4] not in mastered), key=lambda item: priorities.get(item[2], len(weak)), default=None)
    if target:
        if target[2] in weak:
            return target, '针对你的薄弱项', '结合近期学习表现，优先补练当前薄弱项'
        return target, '课程主线下一节', '沿课程主线练习下一项尚未掌握的能力'
    return None


def _finished_lessons(conn, language, start):
    try:
        return {tuple(row) for row in conn.execute('''SELECT course_id, lesson_id FROM course_lessons
                 WHERE language = ? AND outcome = 'finished' AND ended_at >= ?''', (language, start))}
    except sqlite3.OperationalError:  # Older databases may lack course history.
        return set()


def compute_steps(conn, language: str, now=None, *, skipped_ids: set[str] | None = None,
                  saved_targets: dict | None = None) -> dict:
    """Compute live steps without persisting changes to the caller's database."""
    # The existing review and course readers can sync cards, ensure tables, and
    # expire a lesson. Use their results without saving those incidental writes.
    conn.execute('SAVEPOINT daily_compute')
    try:
        return _compute_steps(conn, language, now or clock.now(), set(skipped_ids or ()), saved_targets or {})
    finally:
        conn.execute('ROLLBACK TO daily_compute')
        conn.execute('RELEASE daily_compute')


def _compute_steps(conn, language, now, skipped_ids, saved_targets):
    day = now.strftime('%Y-%m-%d')
    start = day + ' 00:00:00'
    end = clock.stamp(now)
    week = (now - timedelta(days=6)).strftime('%Y-%m-%d') + ' 00:00:00'
    prof = profile.get_profile(conn, language)
    daily_minutes = prof['daily_minutes']
    ulm.ensure(conn)
    dash = ulm.dashboard(conn, language, now) if graph.load_graph(language) is not None else None
    top_error = dash['errors'][0] if dash and dash['errors'] else None
    error_bucket = top_error['bucket'] if top_error and top_error['count'] else None
    activity = {kind: (total, today, recent) for kind, total, today, recent in conn.execute('''
        SELECT kind, count(*), sum(at >= ?), sum(at >= ?) FROM study_events
        WHERE language = ? AND kind IN ('reading', 'listening', 'review', 'dictation', 'diagnostic')
        GROUP BY kind''', (start, week, language))}
    diagnosed_at = prof.get('diagnostic_completed_at')
    real_study_count = sum(counts[0] for counts in activity.values())
    opportunity_count = conn.execute('SELECT count(*) FROM skill_opportunities WHERE language = ?', (language,)).fetchone()[0]
    needs_diagnostic = not diagnosed_at and real_study_count < 3 and opportunity_count < 5
    diag_done_today = bool((diagnosed_at or '').startswith(day) or activity.get('diagnostic', (0, 0, 0))[1])
    summary = cards.summary(conn, language)
    pending = summary['due_now'] + summary['new_available']
    reviewed_today = conn.execute('''SELECT count(*) FROM review_log l JOIN review_cards c ON c.id = l.card_id
        WHERE c.language = ? AND l.at >= ? AND l.weak = 0''', (language, start)).fetchone()[0]
    overview = course.planner.overview(conn, language, now)

    steps = []
    built_in = any(ident in course.lessons.courses() for ident in _BUILTIN_COURSES.get(language, ()))
    if (needs_diagnostic or diag_done_today) and (overview['active'] or built_in):
        course_id = overview['course']['id'] if overview['active'] else prof['goal_exam']
        steps.append(_step('diagnostic', 'diagnostic', '9 分钟水平摸底', '测完自动跳过已会内容、锁定薄弱项',
                           9, diag_done_today, skipped_ids,
                           {'type': 'diagnostic', 'language': language, 'course_id': course_id}, strand='form',
                           rationale='尚未建立多维能力画像，9 分钟快筛锁定起点与弱项'))

    if pending > 0 or reviewed_today > 0:
        target = saved_targets.get('review_target') or min(pending + reviewed_today, max(5, min(20, daily_minutes // 2)))
        minutes = max(2, min(8, round(target * 0.4)))
        completed = reviewed_today >= target or (reviewed_today > 0 and pending == 0)
        title = (f'已完成 {reviewed_today} 张复习' if completed or 'review' in skipped_ids
                 else f'复习 {target} 张卡')
        subtitle = f'到期 {summary["due_now"]} 张 · 新卡 {summary["new_available"]} 张'
        steps.append(_step('review', 'review', title, subtitle, minutes, completed, skipped_ids,
                           {'type': 'review', 'language': language, 'limit': target}, strand='form',
                           rationale='间隔检索练习：趁记忆衰减前巩固到期卡片'))

    if overview['active']:
        finished = _finished_lessons(conn, language, start)
        target = _lesson_target(conn, language, now, overview, prof, dash, saved_targets, finished, skipped_ids)
        if target:
            (course_id, lesson, _, _, skill_id), subtitle, rationale = target
            mode, minutes = ('pretest', 5) if lesson.cards[-1].type == 'quiz' else ('full', 8)
            steps.append(_step('lesson', 'lesson', lesson.title, subtitle, minutes,
                               (course_id, lesson.id) in finished, skipped_ids,
                               {'type': 'lesson', 'language': language, 'course_id': course_id,
                                'lesson_id': lesson.id, 'mode': mode},
                               strand='form', rationale=rationale, skill_id=skill_id))

    _, reading_today, reading_week = activity.get('reading', (0, 0, 0))
    _, listening_today, listening_week = activity.get('listening', (0, 0, 0))
    balance = dash['strands'] if dash else {}
    include_output = daily_minutes >= 20 or balance.get('most_deficient') == 'output'
    prefer_fluency = False
    if dash:
        strands = balance['strands']
        prefer_fluency = (error_bucket == 'fluency_automaticity'
                          or (strands['fluency']['deficit_minutes'] > strands['input']['deficit_minutes']
                              and strands['fluency']['minutes'] == 0
                              and bool(real_study_count or reading_today or listening_today))
                          or bool(saved_targets.get('fluency_mode')) or 'fluency' in skipped_ids)
    room_for_both = len(steps) + 2 + include_output <= 5
    include_input = not prefer_fluency or (room_for_both and (
        'input' in skipped_ids or (daily_minutes >= 25 and 'input_kind' in saved_targets
                                   and 'fluency_mode' in saved_targets)))
    extra_fluency = dash is not None and not prefer_fluency and daily_minutes >= 25 and room_for_both
    if include_input:
        steps.append(_input_step(conn, language, prof, skipped_ids, saved_targets, error_bucket,
                                 reading_today, reading_week, listening_today, listening_week))
    if prefer_fluency or extra_fluency:
        steps.append(_fluency_step(conn, language, start, end, skipped_ids, saved_targets))
    if include_output:
        steps.append(_output_step(conn, language, now, start, end, skipped_ids, dash, error_bucket))

    remaining = [step for step in steps if not step['done']]
    total = len(steps)
    done = total - len(remaining)
    return dict(date=day, language=language, profile=prof, steps=steps,
                current_step=remaining[0] if remaining else None,
                progress=dict(done=done, total=total, pct=round(done / total * 100) if total else 100),
                estimated_minutes=sum(step['minutes'] for step in remaining),
                total_minutes=sum(step['minutes'] for step in steps),
                all_done=bool(total) and done == total, needs_diagnostic=needs_diagnostic,
                ulm_summary=_ulm_summary(dash, top_error))


def _input_step(conn, language, prof, skipped_ids, saved_targets, error_bucket,
                reading_today, reading_week, listening_today, listening_week):
    input_kind = saved_targets.get('input_kind')
    if input_kind not in ('reading', 'listening'):
        weak = prof['weak_skills']
        prefer_listening = error_bucket == 'phonology_decoding' or (
            error_bucket != 'lexical_gap' and 'listening' in weak and 'reading' not in weak)
        input_kind = ('listening' if listening_week < reading_week
                      or (listening_week == reading_week and prefer_listening) else 'reading')
    if input_kind == 'listening':
        fmt = _LISTENING_FORMATS.get(insights.weakest_type(conn, language, 'listening'), 'auto')
        difficulty = prof['recommended_difficulty']
        return _step('input', 'listening', '听力精练（1 组）', f'难度：{difficulty} · 盲听 + 精听', 6,
                     bool(listening_today), skipped_ids,
                     {'type': 'listening', 'language': language, 'format': fmt, 'difficulty': difficulty},
                     strand='input', rationale='用一组听力练习理解目标语言的声音与信息')
    return _step('input', 'reading', '精读 1 篇（带题）', '系统已为你选好材料，点开即读', 7,
                 bool(reading_today), skipped_ids, {'type': 'reading_quick', 'language': language},
                 strand='input', rationale='用一篇阅读材料练习从上下文理解信息')


def _fluency_step(conn, language, start, end, skipped_ids, saved_targets):
    counts = dict(conn.execute('''SELECT mode, count(*) FROM fluency_samples
        WHERE language = ? AND at <= ? GROUP BY mode''', (language, end)))
    mode = saved_targets.get('fluency_mode') or fluency.MODES[min(fluency.MODES, key=lambda key: counts.get(key, 0))]
    done = conn.execute('''SELECT 1 FROM study_phases WHERE language = ? AND strand = 'fluency'
                           AND at BETWEEN ? AND ? LIMIT 1''', (language, start, end)).fetchone() is not None
    return _step('fluency', 'fluency', '流利度练习', '用熟悉的材料限时练习', 5, done, skipped_ids,
                 {'type': 'fluency', 'mode': mode, 'language': language},
                 strand='fluency', rationale='近 7 天流利度练习不足，用零生词材料提升反应速度')


def _output_step(conn, language, now, start, end, skipped_ids, dash, error_bucket):
    words = [word['lemma'] for word in cards.due_vocab(conn, language, 3)]
    chatted = conn.execute('''SELECT 1 FROM messages m JOIN sessions s ON s.id = m.session_id
        WHERE m.role = 'user' AND COALESCE(m.language, s.language) = ? AND m.created_at >= ? LIMIT 1''',
                           (language, start)).fetchone()
    spoken_at = clock.parse((coach_bridge.latest_lessons(conn).get(language) or {}).get('date'))
    done = tblt.completed_today(conn, language, start, end) or bool(chatted) or (
        spoken_at is not None and spoken_at.date() == now.date())
    skills = []
    if dash:
        frontier = dash['frontier']
        skills.extend(node['id'] for node in frontier['remediation'])
        if error_bucket:
            skills.extend(node['id'] for node in sorted(dash['nodes'], key=lambda n: (n['mastery'], n['id']))
                          if node['error_bucket'] == error_bucket)
        for key in ('due_review', 'eligible_new'):
            if frontier[key]:
                skills.append(frontier[key][0]['id'])
    if tpl := tblt.recommend_template(conn, language, skills):
        return _step('output', 'output', f'微任务输出：{tpl["title"]}', tpl['learner_brief'], 5, done, skipped_ids,
                     {'type': 'tblt', 'language': language, 'template_id': tpl['id'], 'skill_id': tpl['primary_skill'],
                      'title': tpl['title'], 'words': words}, strand='output', skill_id=tpl['primary_skill'],
                     rationale='有意义输出：在真实信息差/语体场景里强制用出来')
    subtitle = ('用这几个词跟糖糖聊两句：' + '、'.join(words) if words
                else '跟糖糖用目标语言聊两句，或上一节口语课')
    return _step('output', 'output', '用目标语言聊两句', subtitle, 5, done, skipped_ids,
                 {'type': 'output', 'language': language, 'words': words}, strand='output',
                 rationale='用目标语言进行有意义的交流，练习主动表达')


def _ulm_summary(dash, top_error):
    if dash is None:
        return None
    return dict(abilities=dash['abilities'], strands=dash['strands'], top_error=top_error,
                remediation_count=len(dash['frontier']['remediation']),
                mastered_count=sum(node['status'] == 'mastered' for node in dash['nodes']),
                proficient_count=sum(node['status'] in ('proficient', 'mastered') for node in dash['nodes']),
                total_nodes=len(dash['nodes']))


def get_or_create(conn, language: str, now=None, *, force_refresh: bool = False) -> dict:
    return _save_session(conn, language, now or clock.now(), force_refresh=force_refresh)


def skip_step(conn, language: str, step_id: str, now=None) -> dict:
    return _save_session(conn, language, now or clock.now(), step_id=step_id)


def _save_session(conn, language, now, *, force_refresh=False, step_id=None):
    day = now.strftime('%Y-%m-%d')
    stamp = clock.stamp(now)
    conn.execute('SAVEPOINT daily_session')
    try:
        ensure(conn)
        # Serialize read/modify/write for skips, target pins and the completion event.
        conn.execute('UPDATE daily_sessions SET status = status WHERE 0')
        row = conn.execute('SELECT status, plan_json, completed_at FROM daily_sessions WHERE date = ? AND language = ?',
                           (day, language)).fetchone()
        previous = json.loads(row[1]) if row and not force_refresh else {}
        skipped = set(previous.get('skipped_ids', ()))
        targets = previous.get('targets', {})
        plan = compute_steps(conn, language, now, skipped_ids=skipped, saved_targets=targets)
        if step_id is not None:
            if not any(step['id'] == step_id for step in plan['steps']):
                raise ValueError('没有这一步')
            skipped.add(step_id)
            plan = compute_steps(conn, language, now, skipped_ids=skipped, saved_targets=targets)

        for step in plan['steps']:
            if step['id'] == 'review':
                targets['review_target'] = step['action']['limit']
            elif step['id'] == 'lesson':
                targets['lesson_id'] = step['action']['lesson_id']
                targets['lesson_course_id'] = step['action']['course_id']
                targets['lesson_subtitle'] = step['subtitle']
                targets['lesson_rationale'] = step['rationale']
            elif step['id'] == 'input':
                targets['input_kind'] = step['kind']
            elif step['id'] == 'fluency':
                targets['fluency_mode'] = step['action']['mode']

        status = 'completed' if plan['all_done'] else 'active'
        completed_at = row[2] if row else None
        first_completion = plan['all_done'] and not completed_at and (row is None or row[0] != 'completed')
        if first_completion:
            completed_at = stamp
        plan_json = json.dumps(dict(steps=plan['steps'], skipped_ids=sorted(skipped), targets=targets), ensure_ascii=False)
        conn.execute('''INSERT INTO daily_sessions
            (date, language, status, plan_json, started_at, updated_at, completed_at) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, language) DO UPDATE SET status = excluded.status, plan_json = excluded.plan_json,
                updated_at = excluded.updated_at, completed_at = excluded.completed_at''',
                     (day, language, status, plan_json, stamp, stamp, completed_at))
        payload = {'steps': plan['progress']['total']}
        if first_completion:
            store.record_event(conn, 'daily_complete', language, f'daily:{day}', payload, at=stamp)
    except BaseException:
        conn.execute('ROLLBACK TO daily_session')
        raise
    finally:
        conn.execute('RELEASE daily_session')

    if first_completion:
        hooks.emit_soon('study.daily_completed', None, {'language': language, **payload})
    return {**plan, 'status': status}


def _library_reading(conn, language):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'study_documents'").fetchone():
        return None
    # Reader metadata uses `lang` and `openedAt`. PDFs can open by document ID.
    # Reading events refer to the document or to its associated exercise.
    row = conn.execute('''WITH documents AS (
            SELECT id, rowid, file IS NOT NULL AS has_file,
                   CASE WHEN json_valid(metadata_json) THEN metadata_json END AS meta
            FROM study_documents
        )
        SELECT d.id, json_extract(d.meta, '$.title'),
               CASE WHEN json_type(d.meta, '$.text') = 'text' THEN json_extract(d.meta, '$.text') ELSE '' END
        FROM documents d
        WHERE coalesce(json_extract(d.meta, '$.lang'), json_extract(d.meta, '$.language')) = ?
            AND coalesce(json_extract(d.meta, '$.source'), '') != 'workspace-agent'
            AND (d.has_file OR (json_type(d.meta, '$.text') = 'text' AND trim(json_extract(d.meta, '$.text')) != ''))
        ORDER BY EXISTS (
            SELECT 1 FROM study_events e LEFT JOIN reading_exercises r ON r.id = e.ref
            WHERE e.language = ? AND e.kind = 'reading'
                AND (e.ref = d.id OR e.ref = nullif(json_extract(d.meta, '$.url'), '')
                     OR r.source_url = nullif(substr(json_extract(d.meta, '$.url'), 1, 700), '')
                     OR (coalesce(json_extract(d.meta, '$.url'), '') = '' AND coalesce(r.source_url, '') = ''
                         AND r.title = substr(json_extract(d.meta, '$.title'), 1, 320)))
        ), CAST(json_extract(d.meta, '$.openedAt') AS INTEGER) DESC, d.rowid DESC LIMIT 1''',
                       (language, language)).fetchone()
    if row:
        return dict(source='library', language=language, title=row[1] or '阅读材料', text=row[2],
                    course_id=None, lesson_id=None, doc_id=row[0])
    return None


def _course_passages(conn, language):
    active, enabled = course.planner.selected(conn, language)
    outlines = course.lessons.courses()
    course_ids = dict.fromkeys(([active.id] if enabled else []) + list(_BUILTIN_COURSES.get(language, ())))
    for course_id in course_ids:
        outline = outlines.get(course_id)
        if outline is None or outline.language != language:
            continue
        for section, lesson in course.lessons.available(outline):
            if section.venue != 'reading' or lesson.cards[-1].type != 'quiz':
                continue
            groups = (group for question_set in lesson.cards[-1].sets for group in question_set.groups)
            passage = next((group for group in groups if len(group.text or '') >= 120), None)
            if passage is not None:
                yield dict(source='course_passage', language=language, title=passage.label or lesson.title,
                           text=passage.text, course_id=course_id, lesson_id=lesson.id, doc_id=None)


def pick_reading(conn, language: str) -> dict:
    material = _library_reading(conn, language)
    if material is not None:
        return material
    finished = _finished_lessons(conn, language, clock.today() + ' 00:00:00')
    first = None
    for passage in _course_passages(conn, language):
        if (passage['course_id'], passage['lesson_id']) not in finished:
            return passage
        if first is None:
            first = passage
    if first is not None:
        return first
    raise ValueError('这门语言还没有可读材料')
