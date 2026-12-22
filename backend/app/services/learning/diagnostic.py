"""Nine-minute placement with deterministic, separately scored diagnostic blocks."""
import json
import math
import random
import re
import unicodedata
from collections import Counter, defaultdict, deque
from functools import lru_cache
from itertools import islice
from pathlib import Path

from fastapi import HTTPException
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, ValidationError

from .. import clock, course, hooks
from ..course import lesson, lessons
from . import fluency, profile, store

_NO_COURSE = '这门语言还没有可用的诊断课程'
_QUESTION_TYPES = {
    lessons.Question: 'choice',
    lessons.BlankQuestion: 'blank',
    lessons.OrderQuestion: 'order',
}
_EXPECTED = {'choice': 'answer', 'blank': 'accept', 'order': 'chunks'}
_PRIVATE_FIELDS = {'answer', 'accept', 'chunks', 'extra', 'why', 'first_lesson'}


def ensure(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS diagnostic_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        language TEXT NOT NULL,
        course_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        answers_json TEXT,
        result_json TEXT,
        started_at TEXT NOT NULL,
        finished_at TEXT
    )""")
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
    fluency.ensure_phases(conn)
    store.ensure_course_mistakes(conn)


BUDGETS = {'lextale': 120, 'ctest_cloze': 120, 'listen_split': 180, 'short_produce': 120}
BUDGET_SECONDS = sum(BUDGETS.values())
MODALITIES = ('reading', 'listening', 'writing', 'vocab_grammar')

# Ordered, interleaved real and invented forms. Anchor difficulty is in Elo units.
LEXICAL = {
    'en': [
        ('ambiguous', True, -0.8), ('mensible', False, -0.6), ('mitigate', True, -0.4),
        ('pragmatic', True, -0.2), ('plaudate', False, 0.0), ('alleviate', True, 0.0),
        ('discrepancy', True, 0.2), ('prolificate', False, 0.3), ('ubiquitous', True, 0.4),
        ('ephemeral', True, 0.6), ('scrivenered', False, 0.6), ('corroborate', True, 0.8),
    ],
    'ja': [
        ('勉強', 'べんきょう', True, -1.3), ('検導', 'けんどう', False, -0.8),
        ('手紙', 'てがみ', True, -1.1), ('娘', 'むすめ', True, -0.9), ('発論', 'はつろん', False, -0.3),
        ('妥当', 'だとう', True, -0.1), ('懸念', 'けねん', True, 0.1), ('整約', 'せいやく', False, 0.2),
        ('曖昧', 'あいまい', True, 0.2), ('相殺', 'そうさい', True, 0.5),
        ('連規', 'れんき', False, 0.5), ('払拭', 'ふっしょく', True, 0.8),
    ],
}

EN_CTEST = (
    'Our town opened a new library last spring. On opening day, th[1] mayor visi[2] the building. '
    'She ma[3] a short speech and thanked everyone w[4] helped with the project. '
    'A recent survey prov[5] evidence that evening hours would bene[6] local families.'
)
CLOZE = {
    'en': [
        ('th', 'e', 'en.f.articles_det'), ('visi', 'ted', 'en.f.verb_tense'),
        ('ma', 'de', 'en.f.collocations'), ('w', 'ho', 'en.f.clause_roles'),
        ('prov', 'ided', 'en.f.collocations'), ('bene', 'fit', 'en.f.core_vocab'),
    ],
    'ja': [
        ('私は駅の前の本屋【　】雑誌を買いました。', 'で', 'ja.f.core_particles'),
        ('午後三時【　】、駅の改札の前で会いましょう。', 'に', 'ja.f.core_particles'),
        ('雨【　】降っていますから、傘を持って行ってください。', 'が', 'ja.f.core_particles'),
        ('弟は新しい自転車【　】買いました。', 'を', 'ja.f.core_particles'),
        ('昨日は上司に三時間も【　】。（待つ → 使役受身・丁寧な過去形）',
         '待たされました', 'ja.f.verb_conjugation'),
        ('「電車の遅延」の「遅延」をひらがなで書いてください。', 'ちえん', 'ja.f.kanji_reading'),
    ],
}
JA_WAIT_VARIANTS = ['待たされました', '待たせられました']

# Each written question checks the meaning of the transcript from a different angle.
LISTENING = {
    'en': [
        (('The concert starts at eight, not at six. Shall we have dinner first?',
          'Good idea. Let’s meet at seven by the café.'),
         'When does the concert start?', ['At six', 'At eight', 'At seven'], 1,
         'What do they plan to do before the concert?', ['Have dinner', 'Visit a shop', 'Go home'], 0),
        (('I can pick up the package on Friday, but not before noon.',
          'That’s fine. I’ll leave it with the front desk.'),
         'When can the first speaker pick up the package?', ['On Thursday', 'Before noon on Friday',
                                                            'At noon or later on Friday'], 2,
         'Where should the first speaker look for the package?', ['At the front desk', 'In a shop', 'At home'], 0),
        (('The room at the end of the hall is free, but it has no chairs.',
          'Then let’s use the room across from the office. There are enough chairs there.'),
         'Which room will they use?', ['The one across from the office', 'The one at the end of the hall',
                                     'The office itself'], 0,
         'Why do they reject the first room?', ['It is locked', 'It is too far away', 'It has no chairs'], 2),
    ],
    'ja': [
        (('来週の会議は火曜じゃなくて、水曜の午前に変わりました。',
          '分かりました。資料は火曜までに送ります。'),
         '会議はいつありますか。', ['火曜日の午前', '水曜日の午前', '水曜日の午後'], 1,
         '二人目の人は会議より前に何をしますか。', ['部屋を予約する', '会議を取り消す', '資料を送る'], 2),
        (('切符は一枚お願いします。大人一人です。',
          'はい。改札はこの階ですが、ホームへは階段を下りてください。'),
         '何枚の切符を買いますか。', ['一枚', '二枚', '三枚'], 0,
         'ホームへ行くにはどうしますか。', ['階段を上る', '階段を下りる', '同じ階を歩く'], 1),
        (('入口に赤いかばんがありました。あなたのですか。',
          'いいえ、私のは青いです。椅子の下に置きました。'),
         '二人目の人のかばんは何色ですか。', ['赤', '白', '青'], 2,
         '二人目の人はどこにかばんを置きましたか。', ['椅子の下', '入口', '机の上'], 0),
    ],
}

PRODUCTION = {
    'en': {
        'prompt': 'Write a short, polite message to reschedule an appointment to Thursday at 3 p.m. '
                  'Ask the recipient to confirm the new time.',
        'slots': [
            ('new_time', 'en.t.writing_email_task', [
                r"\b(?:reschedul\w*|mov(?:e|ing)|chang(?:e|ing)|switch\w*|rebook\w*|"
                r"new (?:time|appointment)|instead|(?:could|can|may) we (?:meet|do|make))\b",
                r"\b(?:thursday|thurs?\.?)\b",
                r"\b(?:3(?::00)?\s*p\.?\s*m\.?|15:00|three\s*(?:p\.?\s*m\.?|in the afternoon)|"
                r"3(?::00)?\s+in the afternoon)\b",
            ]),
            ('confirmation', 'en.t.writing_email_task', [
                r"\b(?:(?:please|could you|can you|would you|kindly)\s+(?:confirm|let me know)|"
                r"confirm (?:the (?:new )?time|if|whether|by)|let me know (?:if|whether)|"
                r"(?:does|would) (?:that|this|the (?:new )?time) (?:work|suit you)|"
                r"(?:is|would) (?:that|this) (?:ok(?:ay)?|all right|possible))\b",
            ]),
            ('register', 'en.d.register_tone', [
                r"\b(?:please|could (?:you|we|i)|would you|may (?:i|we)|thank(?:s| you)|"
                r"i (?:appreciate|apologize)|sorry)\b",
            ]),
        ],
    },
    'ja': {
        'prompt': '電車の遅れで15分遅れることを同僚に丁寧に伝え、先に始めてほしいと頼んでください。',
        'slots': [
            ('delay', 'ja.f.daily_speech_acts', [
                r'(?:電車|列車|鉄道)[^。！？\n]{0,15}(?:遅れ|遅延|止ま|運転見合わせ)',
                r'(?:15|十五|じゅうご)分(?:ほど|ぐらい|くらい|程度)?[^。！？\n]{0,10}(?:遅|かか|着)',
            ]),
            ('start_first', 'ja.f.daily_speech_acts', [
                r'(?:先に|先行して|私抜きで|私を待たずに)[^。！？\n]{0,20}(?:始め|開始)',
            ]),
            ('register', 'ja.d.keigo_register', [
                r'(?:ください|いただけ|いただけますか|ませんか|でしょうか|お願いします|すみません|申し訳|ます)',
            ]),
        ],
    },
}

DECODING = {'en': 'en.f.phonology_stress', 'ja': 'ja.f.mora_duration'}
LISTEN_MEANING = {'en': 'en.d.connected_listening', 'ja': 'ja.d.listening_action'}
READ_MEANING = {'en': 'en.t.reading_daily_info', 'ja': 'ja.d.text_cohesion'}
LEXICAL_SKILL = {'en': 'en.f.core_vocab', 'ja': 'ja.t.n1_vocab_context'}


@lru_cache(maxsize=2)
def _curriculum(language):
    if language not in LEXICAL:
        raise ValueError(_NO_COURSE)
    path = Path(__file__).resolve().parents[2] / 'data' / 'curriculum' / f'graph_{language}.json'
    return json.loads(path.read_text(encoding='utf-8'))


def _blocks(language):
    lexical = []
    for word, *entry in LEXICAL[language]:
        correct, anchor = entry[-2:]
        item = {'word': word, 'answer': correct, 'anchor_b': anchor, 'skill_id': LEXICAL_SKILL[language]}
        if language == 'ja':
            item['reading'] = entry[0]
        lexical.append(item)
    cloze = []
    for stem, answer, skill_id in CLOZE[language]:
        # English accepts both a missing suffix and the fully restored word.
        if language == 'en':
            accept = [answer, stem + answer]
        else:
            accept = JA_WAIT_VARIANTS if skill_id == 'ja.f.verb_conjugation' else [answer]
        cloze.append({'stem': stem, 'accept': accept, 'skill_id': skill_id})
    listening = []
    for script, question, options, answer, meaning_question, meaning_options, meaning_answer in LISTENING[language]:
        lines = [{'who': who, 'text': text} for who, text in zip('AB', script)]
        listening.append({'lines': lines, 'question': question, 'options': options, 'answer': answer,
                          'transcript': '\n'.join(script), 'meaning_question': meaning_question,
                          'meaning_options': meaning_options, 'meaning_answer': meaning_answer})
    return {'lextale': lexical, 'ctest_cloze': cloze, 'listen_split': listening, 'short_produce': PRODUCTION[language]}


def _public_blocks(language, blocks, run_id):
    public = {name: {'budget_seconds': budget} for name, budget in BUDGETS.items()}
    public['lextale']['items'] = [{key: item[key] for key in ('word', 'reading') if key in item}
                                for item in blocks['lextale']]
    public['ctest_cloze']['items'] = [
        {**{key: item[key] for key in ('stem', 'passage') if key in item}, 'slot': i + 1}
        for i, item in enumerate(blocks['ctest_cloze'])]
    if language == 'en':
        public['ctest_cloze']['text'] = EN_CTEST
    public['listen_split']['items'] = [
        {**{key: item[key] for key in ('question', 'options', 'transcript', 'meaning_question', 'meaning_options')},
         'audio_url': f'/api/diagnostic/{run_id}/audio/{i}'} for i, item in enumerate(blocks['listen_split'])]
    public['listen_split']['instructions'] = 'Answer the audio question before opening the transcript.'
    public['short_produce']['prompt'] = blocks['short_produce']['prompt']
    return public


def _resolve(conn, language, course_id):
    _curriculum(language)
    available = {preset.id: preset for preset in course.presets().values() if preset.language == language}
    goal = profile.get_profile(conn, language)['goal_exam']
    for ident in (course_id, goal, course.language_settings(conn, language).preset, profile.DEFAULT_EXAMS[language]):
        if ident in available:
            return ident, available[ident]
        if ident == f'{language}-everyday' or (ident == 'general' and ident == course_id):
            return ident, None
    if available:
        outline = next(iter(available.values()))
        return outline.id, outline
    return goal, None


def _round_robin(streams):
    active = deque(map(iter, streams))
    while active:
        stream = active.popleft()
        item = next(stream, None)
        if item is not None:
            yield item
            active.append(stream)


def _question_items(quiz, course_id, lesson_id, include_audio):
    questions, fills = [], []
    index = 0
    for group in quiz.sets[0].groups:
        authored = group.items or []
        offset = index
        index += len(authored)
        if (group.audio is not None and not include_audio) or len(group.text or '') > 900:
            continue
        context = group.model_dump(exclude_none=True, include={'label', 'look', 'text', 'audio'})
        if group.fill:
            context['fill'] = lessons.GAPS.sub('___', group.fill)
        for i, question in enumerate(authored, offset):
            kind = _QUESTION_TYPES[type(question)]
            item = {**context, **question.model_dump(exclude_none=True, exclude={'point'}),
                    'question_type': kind, 'point_id': question.point}
            if kind == 'order':
                pool = question.chunks + (question.extra or [])
                random.Random(f'diag:{course_id}:{lesson_id}:{i}').shuffle(pool)
                item.update(pool=pool, slots=len(question.chunks))
            questions.append(item)
        if group.fill:
            for i, expected in enumerate(lessons.GAPS.findall(group.fill)[:2]):
                fills.append({**context, 'question_type': 'blank', 'stem': f'补全第 {i + 1} 处空缺。',
                              'accept': [expected], 'point_id': group.tags[i],
                              'why': group.notes[i] if group.notes else ''})
    return questions, fills


def _part_items(outline, section, part, holders, include_audio):
    question_lessons, fill_lessons = [], []
    metadata = {'section_id': section.id, 'section_title': section.title, 'part_title': part.title,
                'first_lesson': part.lessons[0] if len(part.lessons) >= 2 else None}
    for ident in part.lessons:
        if ident in holders or ident.endswith('-overview'):
            continue
        lesson = lessons.load(outline.id, ident)
        if lesson is None or lesson.cards[-1].type != 'quiz':
            continue
        questions, fills = _question_items(lesson.cards[-1], outline.id, ident, include_audio)
        for item in questions + fills:
            item.update(metadata, lesson_id=ident)
        if questions:
            question_lessons.append(questions)
        if fills:
            fill_lessons.append(fills)
    if question_lessons:
        yield from _round_robin(question_lessons)
    else:
        yield from islice(_round_robin(fill_lessons), 2)


def _section_items(outline, section, holders, include_audio):
    return _round_robin(_part_items(outline, section, part, holders, include_audio)
                        for part in section.parts or [section])


def _dump(value):
    return json.dumps(value, ensure_ascii=False)


def _lesson_skill(curriculum, ident):
    matches = (mapping for mapping in curriculum['mappings']['lesson_prefixes']
               if ident.startswith(mapping['prefix']))
    match = max(matches, key=lambda mapping: len(mapping['prefix']), default=None)
    return match['skill'] if match else None


def start(conn, language: str, course_id: str | None = None, include_audio: bool = False,
          max_items: int = 10) -> dict:
    course_id, outline = _resolve(conn, language, course_id)
    curriculum = _curriculum(language)
    blocks = _blocks(language)
    items, overview_units, unit_skills = [], [], {}
    if outline:
        # Existing clients can still use the authored item list and flat answers.
        holders = lessons.holders(outline)
        candidates = _round_robin(_section_items(outline, section, holders, include_audio) for section in outline.sections)
        items = list(islice(candidates, min(12, max(4, max_items))))
        for section in outline.sections:
            for ident in section.lessons:
                if ident.endswith('-overview'):
                    overview_units.append(ident)
                elif skill := _lesson_skill(curriculum, ident):
                    unit_skills[ident] = skill
        if language == 'ja':
            _supplement_japanese_reading(blocks, outline, unit_skills, holders)
    payload = {'blocks': blocks, 'items': items, 'overview_units': overview_units, 'unit_skills': unit_skills}
    ensure(conn)
    started_at = clock.stamp()
    run_id = conn.execute(
        """INSERT INTO diagnostic_runs (language, course_id, payload_json, started_at)
           VALUES (?, ?, ?, ?)""", (language, course_id, _dump(payload), started_at)).lastrowid
    public_items = [{key: value for key, value in item.items() if key not in _PRIVATE_FIELDS} for item in items]
    return {'run_id': run_id, 'language': language, 'course_id': course_id, 'started_at': started_at,
            'budget_seconds': BUDGET_SECONDS, 'blocks': _public_blocks(language, blocks, run_id),
            'items': public_items}


def _supplement_japanese_reading(blocks, outline, unit_skills, holders):
    """Use an authored kanji reading when it can be presented as a written slot."""
    for ident, skill_id in unit_skills.items():
        if ident in holders or skill_id != 'ja.f.kanji_reading':
            continue
        authored = lessons.load(outline.id, ident)
        if authored is None or authored.cards[-1].type != 'quiz':
            continue
        questions, _ = _question_items(authored.cards[-1], outline.id, ident, include_audio=False)
        for item in questions:
            match = re.search(r'「([^」]+)」の読み', item['stem'])
            if not match or 'fill' in item:
                continue
            if item['question_type'] == 'blank':
                accept = item['accept']
            elif item['question_type'] == 'choice':
                accept = [item['options'][item['answer']]]
            else:
                continue
            if all(re.fullmatch(r'[ぁ-ゖー]+', answer) for answer in accept):
                blocks['ctest_cloze'][-1] = {
                    'stem': f'「{match[1]}」の読み方をひらがなで書いてください。', 'accept': accept, 'skill_id': skill_id,
                    'lesson_id': ident, 'point_id': item['point_id'], 'why': item['why'],
                    **({'passage': item['text']} if item.get('text') else {}),
                }
                return


def _grade(item, answer):
    kind = item['question_type']
    if kind == 'choice':
        return type(answer) is int and answer == item['answer']
    if kind == 'blank':
        return lessons.accepts(answer, item['accept'])
    return isinstance(answer, list) and answer == item['chunks']


def _review(items, answers):
    return [
        {'index': i, 'section_title': item['section_title'], 'lesson_id': item['lesson_id'],
         'stem': item['stem'], 'user_answer': answer, 'correct': _grade(item, answer),
         'expected': item[_EXPECTED[item['question_type']]], 'why': item['why']}
        for i, (item, answer) in enumerate(zip(items, answers))
    ]


def _placement(payload, review, skip_overviews):
    items = payload['items']
    score = sum(entry['correct'] for entry in review)
    total = len(items)
    accuracy = round(score / total, 3)
    difficulty = 'foundation' if accuracy < 0.5 else 'intermediate' if accuracy < 0.8 else 'challenge'

    sections = {}
    part_grades = defaultdict(list)
    first_lessons = {}
    for item, entry in zip(items, review):
        section_id = item['section_id']
        section = sections.setdefault(section_id, {'id': section_id, 'title': item['section_title'],
                                                   'correct': 0, 'total': 0})
        section['correct'] += entry['correct']
        section['total'] += 1
        part = (section_id, item['part_title'])
        part_grades[part].append(entry['correct'])
        first_lessons[part] = item['first_lesson']

    for section in sections.values():
        fraction = round(section['correct'] / section['total'], 3)
        section.update(accuracy=fraction, status='weak' if fraction < 0.7 else 'ok' if fraction < 1 else 'strong')
    ranked = sorted(sections.values(), key=lambda section: section['accuracy'])
    weak_skills = [section['id'] for section in ranked if section['status'] == 'weak']
    if not weak_skills and ranked[0]['status'] == 'ok':
        weak_skills.append(ranked[0]['id'])

    skipped_units = list(payload['overview_units']) if skip_overviews else []
    minimum_correct = 1 if accuracy >= 0.8 else 2
    for part, grades in part_grades.items():
        if first_lessons[part] and len(grades) >= minimum_correct and all(grades):
            skipped_units.append(first_lessons[part])

    return {'score': score, 'total': total, 'accuracy': accuracy, 'recommended_difficulty': difficulty,
            'sections': list(sections.values()), 'weak_skills': weak_skills,
            'skipped_units': list(dict.fromkeys(skipped_units)), 'items_review': review}


def _record_mistakes(conn, run_id, language, course_id, items, review, now):
    for item, entry in zip(items, review):
        if entry['correct'] or item['question_type'] == 'order':
            continue
        mistake = {key: value for key, value in item.items() if key != 'first_lesson'}
        mistake.update(user_answer=entry['user_answer'], question=item['stem'],
                       paragraph=item.get('text') or item.get('fill'))
        conn.execute(
            """INSERT INTO course_mistakes
               (id, kind, language, course_id, lesson_id, point_id, run_id, payload_json, created_at)
               VALUES (?, 'course_q', ?, ?, ?, ?, ?, ?, ?)""",
            (f"diag:{run_id}:{entry['index']}", language, course_id, item['lesson_id'], item['point_id'],
             run_id, _dump(mistake), now))


class _AnswerBody(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class _ListeningAnswer(_AnswerBody):
    audio: int | None = Field(None, validation_alias=AliasChoices('audio', 'audio_answer'))
    written: int | None = Field(None, validation_alias=AliasChoices('written', 'written_answer', 'meaning',
                                                                    'meaning_answer'))


class _ProductionAnswer(_AnswerBody):
    text: str = Field('', max_length=5000)


class DiagnosticAnswers(_AnswerBody):
    lextale: list[bool | None] = Field(default_factory=list, max_length=12)
    ctest_cloze: list[str | None] = Field(default_factory=list, max_length=6)
    listen_split: list[_ListeningAnswer | None] = Field(default_factory=list, max_length=3)
    short_produce: _ProductionAnswer | None = None
    elapsed_seconds: int | None = Field(None, ge=0)


def _flat_blocks(answers):
    if len(answers) > 22:
        raise HTTPException(422, 'Too many diagnostic answers')
    production = answers[21] if len(answers) == 22 else None
    return {'lextale': answers[:12], 'ctest_cloze': answers[12:18], 'listen_split': answers[18:21],
            'short_produce': {'text': production} if isinstance(production, str) else production}


def _parse(answers):
    try:
        return DiagnosticAnswers.model_validate(_flat_blocks(answers) if isinstance(answers, list) else answers)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False)) from exc


def _block_result(review, count, **metrics):
    total = len(review)
    return {'status': 'sampled' if total else 'unknown', 'sampled': total, 'item_count': count,
            'correct': sum(entry['correct'] for entry in review), 'accuracy': None, 'items': review, **metrics}


def _ratio(results):
    return round(sum(results) / len(results), 3) if results else None


def _choice(options, answer):
    if not 0 <= answer < len(options):
        raise HTTPException(422, 'Diagnostic choice is out of range')
    return answer


def _score_blocks(bank, language, answers):
    reports, evidence = {}, []

    def observe(block, key, skill, correct, **details):
        evidence.append({'key': f'{block}:{key}', 'block': block, 'skill_id': skill, 'correct': correct, **details})

    hits, rejections, review = [], [], []
    for i, (item, answer) in enumerate(zip(bank['lextale'], answers.lextale)):
        if answer is None:
            continue
        correct = item['answer'] == answer
        (hits if item['answer'] else rejections).append(correct)
        review.append({'index': i, 'correct': correct})
        observe('lextale', i, item['skill_id'], correct, anchor_b=item['anchor_b'], bucket='lexical_gap',
                objective={'question_type': 'choice', 'question': item['word'],
                           'options': ['実在する語', '実在しない語'] if language == 'ja' else ['Real word', 'Invented word'],
                           'answer': int(not item['answer']), 'user_answer': int(not answer)})
    hit_rate, reject_rate = _ratio(hits), _ratio(rejections)
    balanced = round((sum(hits) / len(hits) + sum(rejections) / len(rejections)) / 2, 3) if hits and rejections else None
    reports['lextale'] = _block_result(review, len(bank['lextale']), accuracy=balanced, balanced_accuracy=balanced,
                                       hit_rate=hit_rate, correct_rejection_rate=reject_rate)

    review = []
    for i, (item, answer) in enumerate(zip(bank['ctest_cloze'], answers.ctest_cloze)):
        if answer is None or not answer.strip():
            continue
        correct = lessons.accepts(unicodedata.normalize('NFKC', answer), item['accept'])
        review.append({'index': i, 'skill_id': item['skill_id'], 'correct': correct})
        passage = EN_CTEST if language == 'en' else item.get('passage')
        question = f'Complete slot {i + 1} ({item["stem"]}…).' if language == 'en' else item['stem']
        observe('ctest_cloze', i, item['skill_id'], correct, production=True,
                objective={'question_type': 'blank', 'question': question, 'paragraph': passage,
                           'accept': item['accept'], 'user_answer': answer,
                           **{key: item[key] for key in ('lesson_id', 'point_id', 'why') if key in item}})
    reports['ctest_cloze'] = _block_result(review, len(bank['ctest_cloze']),
                                          accuracy=_ratio([item['correct'] for item in review]))

    review, audio_results, written_results = [], [], []
    for i, (item, pair) in enumerate(zip(bank['listen_split'], answers.listen_split)):
        if pair is None or (pair.audio is None and pair.written is None):
            continue
        audio_ok = None if pair.audio is None else _choice(item['options'], pair.audio) == item['answer']
        written_ok = None if pair.written is None else _choice(item['meaning_options'], pair.written) == item['meaning_answer']
        bucket = ''
        if audio_ok is not None:
            audio_results.append(audio_ok)
            decoding = audio_ok or written_ok is True
            if not audio_ok and written_ok is True:
                bucket = 'phonology_decoding'
            elif not audio_ok and written_ok is False:
                bucket = 'lexical_gap' if i == 1 else 'discourse_logic'
            observe('listen_split', f'{i}:audio', (DECODING if decoding else LISTEN_MEANING)[language],
                    audio_ok, modality='listening', bucket=bucket,
                    objective={'question_type': 'choice', 'question': item['question'], 'options': item['options'],
                               'answer': item['answer'], 'user_answer': pair.audio, 'paragraph': item['transcript']})
        if written_ok is not None:
            written_results.append(written_ok)
            observe('listen_split', f'{i}:written', READ_MEANING[language], written_ok, modality='reading',
                    bucket='' if audio_ok is False else 'discourse_logic',
                    objective={'question_type': 'choice', 'question': item['meaning_question'],
                               'options': item['meaning_options'], 'answer': item['meaning_answer'],
                               'user_answer': pair.written, 'paragraph': item['transcript']})
        review.append({'index': i, 'correct': all(v for v in (audio_ok, written_ok) if v is not None),
                       'audio_ok': audio_ok, 'written_ok': written_ok, 'error_signal': bucket or None})
    reports['listen_split'] = _block_result(review, len(bank['listen_split']), accuracy=_ratio(audio_results + written_results),
                                           audio_accuracy=_ratio(audio_results), written_accuracy=_ratio(written_results),
                                           audio_sampled=len(audio_results), written_sampled=len(written_results))

    slots = bank['short_produce']['slots']
    review = []
    if answers.short_produce and answers.short_produce.text.strip():
        text = unicodedata.normalize('NFKC', answers.short_produce.text).casefold().replace('’', "'")
        for slot, skill_id, patterns in slots:
            correct = all(re.search(pattern, text) for pattern in patterns)
            review.append({'slot': slot, 'skill_id': skill_id, 'correct': correct})
            observe('short_produce', slot, skill_id, correct, modality='writing', production=True,
                    bucket='pragmatics_register' if slot == 'register' else 'task_strategy')
    reports['short_produce'] = _block_result(review, len(slots), accuracy=_ratio([item['correct'] for item in review]),
                                             facts_verified=sum(item['correct'] for item in review if item['slot'] != 'register'),
                                             register_ok=review[-1]['correct'] if review else None)
    return reports, evidence


def _record_observation(conn, language, run_id, observation, node, at):
    y = int(observation['correct'])
    skill_id, modality = node['id'], observation.get('modality', node['modality'])
    anchor = observation.get('anchor_b', node['anchor_b'])
    bucket = '' if y else observation.get('bucket', node['error_bucket'])
    inserted = conn.execute("""INSERT INTO skill_opportunities
                               (id, at, language, skill_id, source, modality, assistance, outcome,
                                anchor_b, error_bucket, meta_json)
                               VALUES (?, ?, ?, ?, 'diagnostic', ?, 'independent', ?, ?, ?, ?)
                               ON CONFLICT (id) DO NOTHING""",
                            (f"diag:{run_id}:{observation['key']}", at, language, skill_id, modality, y, anchor, bucket,
                             _dump({'block': observation['block'], 'run_id': run_id,
                                    'apply_transit': False}))).rowcount
    if not inserted:
        return
    prior = conn.execute('SELECT theta, n FROM learner_ability WHERE language = ? AND modality = ?',
                         (language, modality)).fetchone()
    theta, n = prior if prior is not None else (0.0, 0)
    expected = 1 / (1 + math.exp(anchor - theta))
    theta = round(max(-4.0, min(4.0, theta + (y - expected) / (1 + 0.05 * n))), 4)
    conn.execute("""INSERT INTO learner_ability (language, modality, theta, n, updated_at)
                    VALUES (?, ?, ?, ?, ?) ON CONFLICT (language, modality) DO UPDATE SET
                    theta = excluded.theta, n = excluded.n, updated_at = excluded.updated_at""",
                 (language, modality, theta, n + 1, at))
    params = node['bkt']
    prior = conn.execute('SELECT mastery FROM skill_mastery WHERE language = ? AND skill_id = ?',
                         (language, skill_id)).fetchone()
    m = prior[0] if prior is not None else params['L0']
    g, s = params['G_prod' if observation.get('production') else 'G_rec'], params['s']
    q = m * (1 - s) + (1 - m) * g
    posterior = m * (1 - s) / q if y else m * s / (1 - q)
    mastery = round(max(0.01, min(0.995, posterior)), 4)
    # Placement records the posterior observation only. It awards no prerequisite credit.
    conn.execute("""INSERT INTO skill_mastery (language, skill_id, mastery, opportunities, independent_ok, last_at)
                    VALUES (?, ?, ?, 1, ?, ?) ON CONFLICT (language, skill_id) DO UPDATE SET
                    mastery = excluded.mastery, opportunities = skill_mastery.opportunities + 1,
                    independent_ok = skill_mastery.independent_ok + excluded.independent_ok, last_at = excluded.last_at""",
                 (language, skill_id, mastery, y, at))


def _record_objective_mistake(conn, ref, run_id, language, course_id, observation, unit_skills, at):
    item = observation.get('objective')
    if observation['correct'] or item is None:
        return
    skill_id = observation['skill_id']
    unit = item.get('lesson_id') or next((ident for ident, skill in unit_skills.items() if skill == skill_id),
                                         f"diagnostic-{observation['block']}")
    conn.execute("""INSERT INTO course_mistakes
                    (id, kind, language, course_id, lesson_id, point_id, run_id, payload_json, created_at)
                    VALUES (?, 'course_q', ?, ?, ?, ?, ?, ?, ?)""",
                 (f"{ref}:{observation['key']}", language, course_id, unit, item.get('point_id', skill_id), run_id,
                  _dump({**item, 'lesson_title': 'Placement diagnostic', 'skill_id': skill_id}), at))


def _radar(conn, row, payload, answers, saved, now, elapsed):
    language, course_id, run_id = row['language'], row['course_id'], row['id']
    ref = f'diag:{run_id}'
    curriculum = _curriculum(language)
    nodes = {node['id']: node for node in curriculum['nodes']}
    blocks, evidence = _score_blocks(payload['blocks'], language, answers)
    unit_skills = payload['unit_skills']
    by_modality = defaultdict(list)
    touched = set()
    errors = Counter()
    for observation in evidence:
        node = nodes[observation['skill_id']]
        touched.add(node['id'])
        modality = observation.get('modality', node['modality'])
        by_modality[modality].append(observation)
        bucket = observation.get('bucket', node['error_bucket'])
        if not observation['correct'] and bucket:
            errors[bucket] += 1
        _record_observation(conn, language, run_id, observation, node, now)
        _record_objective_mistake(conn, ref, run_id, language, course_id, observation, unit_skills, now)
    ability = {modality: (theta, n) for modality, theta, n in conn.execute(
        'SELECT modality, theta, n FROM learner_ability WHERE language = ?', (language,))}
    modalities = {}
    for modality in MODALITIES:
        observations = by_modality[modality]
        theta, n = ability[modality] if observations else (None, None)
        lex = blocks['lextale']['balanced_accuracy']
        grades = [
            observation['correct'] for observation in observations
            if observation['block'] != 'lextale'
        ]
        if modality == 'vocab_grammar' and lex is not None:
            grades.append(lex)
        modalities[modality] = {'status': 'sampled' if observations else 'unknown', 'sampled': len(observations),
                                'accuracy': _ratio(grades), 'theta': theta, 'n': n}
    mastery = dict(conn.execute('SELECT skill_id, mastery FROM skill_mastery WHERE language = ?', (language,)))
    weak = [ident for ident in sorted(touched, key=lambda ident: (mastery[ident], ident)) if mastery[ident] < 0.75]
    taxonomy = {bucket['id']: bucket for bucket in curriculum['error_buckets']}
    error_count = sum(errors.values())
    error_signals = [{'bucket': ident, 'count': count, 'share': round(count / error_count, 3),
                      'label': taxonomy[ident]['label'],
                      'remedy_hint': taxonomy[ident]['remedy_hint'], 'remedy_strand': taxonomy[ident]['remedy_strand']}
                     for ident, count in sorted(errors.items(), key=lambda item: (-item[1], item[0]))]
    scores = [block['accuracy'] for block in blocks.values() if block['accuracy'] is not None]
    accuracy = _ratio(scores)
    difficulty = saved['recommended_difficulty'] if accuracy is None else (
        'foundation' if accuracy < 0.5 else 'intermediate' if accuracy < 0.8 else 'challenge')
    skipped = list(payload['overview_units']) if saved['skip_overviews'] else []
    skipped.extend(unit for unit, skill in unit_skills.items() if skill in touched and mastery[skill] >= 0.75)
    return {'elapsed_seconds': min(BUDGET_SECONDS, answers.elapsed_seconds if answers.elapsed_seconds is not None else elapsed),
            'blocks': blocks, 'modalities': modalities, 'error_signals': error_signals,
            'unknown_blocks': [name for name in BUDGETS if blocks[name]['status'] == 'unknown'],
            'score': sum(observation['correct'] for observation in evidence), 'total': len(evidence),
            'accuracy': accuracy, 'recommended_difficulty': difficulty,
            'weak_skills': (weak + [signal['bucket'] for signal in error_signals])[:20], 'skipped_units': skipped[:200]}


def _run(conn, run_id):
    ensure(conn)
    row = conn.execute('SELECT * FROM diagnostic_runs WHERE id = ?', (run_id,)).fetchone()
    if row is None:
        raise HTTPException(404, '找不到这次诊断')
    return row


def audio(conn, run_id: int, item_index: int) -> bytes:
    row = _run(conn, run_id)
    bank = json.loads(row['payload_json']).get('blocks', {}).get('listen_split', [])
    if not 0 <= item_index < len(bank):
        raise HTTPException(404, 'Diagnostic audio item not found')
    try:
        return lesson.synthesize(row['language'], bank[item_index]['lines'])
    except Exception as exc:
        raise HTTPException(503, 'Diagnostic audio is temporarily unavailable') from exc


def submit(conn, run_id: int, answers: DiagnosticAnswers | dict | list) -> dict:
    row = _run(conn, run_id)
    if row['finished_at'] is not None:
        raise HTTPException(409, '这次诊断已完成')
    payload = json.loads(row['payload_json'])
    items = payload['items']
    legacy = False
    if isinstance(answers, list):
        has_boolean = any(type(answer) is bool for answer in answers)
        lexical_only = has_boolean and all(type(answer) is bool or answer is None for answer in answers)
        legacy = 'blocks' not in payload or (items and len(answers) <= len(items) and not lexical_only)
    if legacy:
        if not items or len(answers) != len(items):
            raise HTTPException(422, '答案数量与诊断题目数量不符')
        review = _review(items, answers)
    elif 'blocks' in payload:
        structured = _parse(answers)
    else:
        raise HTTPException(422, 'This diagnostic run requires the original flat answer list')
    language, course_id = row['language'], row['course_id']

    # Claim the run before writing any side effects, including when two requests submit it together.
    conn.execute('SAVEPOINT diagnostic_submit')
    try:
        claimed = conn.execute(
            'UPDATE diagnostic_runs SET answers_json = ? WHERE id = ? AND finished_at IS NULL',
            (_dump(answers.model_dump(exclude_unset=True) if isinstance(answers, DiagnosticAnswers) else answers),
             run_id))
        if claimed.rowcount == 0:
            raise HTTPException(409, '这次诊断已完成')
        # Keep completion order for runs submitted in the same second.
        instant = clock.now()
        now = instant.isoformat(sep=' ', timespec='microseconds')
        elapsed = min(BUDGET_SECONDS, max(0, int((instant - clock.parse(row['started_at'])).total_seconds())))
        saved = profile.get_profile(conn, language)
        result = {'run_id': run_id, 'language': language, 'course_id': course_id,
                  'started_at': row['started_at'], 'finished_at': now}
        if legacy:
            result.update(_placement(payload, review, saved['skip_overviews']), elapsed_seconds=elapsed)
            _record_mistakes(conn, run_id, language, course_id, items, review, now)
        else:
            result.update(_radar(conn, row, payload, structured, saved, now, elapsed))
        fluency.record_phase(conn, language, 'form', 'diagnostic', result['elapsed_seconds'], f'diag:{run_id}',
                             {'course_id': course_id, 'unknown_blocks': result.get('unknown_blocks', [])}, now)
        store.record_event(conn, 'diagnostic', language, f'diag:{run_id}',
                           {key: result[key] for key in ('course_id', 'score', 'total', 'accuracy', 'weak_skills',
                                                         'recommended_difficulty')}, at=now)
        if legacy or result['total']:
            profile.save_profile(conn, language, {
                'goal_exam': course_id, 'diagnostic_completed_at': now, 'weak_skills': result['weak_skills'],
                'skipped_units': result['skipped_units'], 'recommended_difficulty': result['recommended_difficulty'],
            }, sync_course=True, sync_listening=True)
        conn.execute('UPDATE diagnostic_runs SET result_json = ?, finished_at = ? WHERE id = ?',
                     (_dump(result), now, run_id))
    except BaseException:
        conn.execute('ROLLBACK TO diagnostic_submit')
        conn.execute('RELEASE diagnostic_submit')
        raise
    conn.execute('RELEASE diagnostic_submit')

    try:
        accuracy = result['accuracy']
        hooks.emit_soon('study.diagnostic_completed', None, {'language': language,
                                                              'accuracy': None if accuracy is None else round(accuracy * 100)})
    except Exception:
        pass
    return result


def latest(conn, language: str) -> dict | None:
    ensure(conn)
    row = conn.execute("""SELECT result_json FROM diagnostic_runs WHERE language = ? AND finished_at IS NOT NULL
                          ORDER BY finished_at DESC, id DESC LIMIT 1""", (language,)).fetchone()
    return json.loads(row[0]) if row else None
