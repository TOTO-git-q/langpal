"""Select one next study move for chat and supervision hooks."""
import json
import logging
import sqlite3
from datetime import timedelta

from . import clock, course
from .learning import daily, graph, insights, tblt

_log = logging.getLogger(__name__)

_STUDY_KINDS = "'reading', 'listening', 'review', 'dictation', 'diagnostic'"
_ACTIVITY_QUERIES = (
    f"SELECT max(at) FROM study_events WHERE language = ? AND kind IN ({_STUDY_KINDS}, 'daily_complete')",
    """SELECT max(l.at) FROM review_log l JOIN review_cards c ON c.id = l.card_id
       WHERE c.language = ? AND l.weak = 0""",
    """SELECT max(ended_at) FROM course_lessons
       WHERE language = ? AND outcome = 'finished' AND ended_at IS NOT NULL""",
)
_STEP_DEFAULTS = {
    "review": ("复习到期卡片", 5, "[do:review]"),
    "reading": ("做一篇阅读", 10, "[do:open reading]"),
    "listening": ("做一组听力", 5, "[do:listen]"),
    "output": ("练习口语", 5, "[do:open coach]"),
    "course": ("上下一课", 5, "[do:lesson]"),
}


def supervision_mode(conn) -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = 'teacher_supervision_mode'").fetchone()
    return row[0] if row and row[0] in ("off", "gentle", "ame") else "ame"


def study_idle_days(conn, language: str, now=None) -> int | None:
    now = now or clock.now()
    timestamps = []
    for query in _ACTIVITY_QUERIES:
        try:
            value = clock.parse(conn.execute(query, (language,)).fetchone()[0])
        except sqlite3.OperationalError:  # Older databases can lack an activity table.
            continue
        if value is not None:
            timestamps.append(value)
    if not timestamps:
        return None
    return max(0, int((now - max(timestamps)).total_seconds() // 86400))


def _learner_profile(conn, language):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (f"learner_profile:{language}",)).fetchone()
    try:
        profile = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        return {}
    return profile if isinstance(profile, dict) else {}


def _saved_steps(conn, language, now):
    date = now.date().isoformat()
    for col in ("plan_json", "steps_json"):
        try:
            row = conn.execute(f"SELECT {col} FROM daily_sessions WHERE date = ? AND language = ?",
                               (date, language)).fetchone()
            parsed = json.loads(row[0]) if row else None
        except (sqlite3.OperationalError, TypeError, ValueError):
            continue
        if col == "plan_json" and isinstance(parsed, dict):
            plan = daily.compute_steps(conn, language, now, skipped_ids=set(parsed.get("skipped_ids") or ()),
                                       saved_targets=parsed.get("targets"))
            return plan["steps"], plan["needs_diagnostic"]
        steps = parsed.get("steps") if isinstance(parsed, dict) else parsed
        if isinstance(steps, list) and steps and all(isinstance(step, dict) and step.get("kind") for step in steps):
            return steps, None
    return None, None


def _legacy_steps(today, next_lesson):
    steps = []
    for step in today["steps"]:
        if step["kind"] == "review" and step.get("count") == 0 and not step["done"]:
            continue  # An empty queue offers no review to start.
        if step["kind"] == "output" and next_lesson:
            step = {**step, "kind": "course", "title": next_lesson["title"]}
        steps.append(step)
    return steps


def _step_details(step):
    kind = step["kind"]
    title, minutes, action = _STEP_DEFAULTS.get(kind, ("继续今天的学习", 5, "[do:daily]"))
    details = {"kind": kind, "title": step.get("title") or title, "subtitle": step.get("subtitle") or "",
               "minutes": step.get("minutes", minutes), "action": step.get("action", action)}
    if step.get("rationale"):
        details["rationale"] = step["rationale"]
    return details


def _one_line(value):
    return " ".join(value.split())


def _recent_mistake(conn, language, now):
    since = clock.stamp(now - timedelta(hours=24))
    until = clock.stamp(now)
    row, cols = None, ()
    for time_col in ("created_at", "at"):
        try:
            cursor = conn.execute(
                f"SELECT * FROM course_mistakes WHERE language = ? AND {time_col} BETWEEN ? AND ? "
                f"ORDER BY {time_col} DESC, id DESC LIMIT 1",
                (language, since, until),
            )
            row = cursor.fetchone()
            cols = tuple(column[0] for column in cursor.description)
            break
        except sqlite3.OperationalError:
            continue
    if row is None:
        return ""
    mistake = dict(zip(cols, row))
    payload = {}
    if isinstance(mistake.get("payload_json"), str):
        try:
            parsed = json.loads(mistake["payload_json"])
            if isinstance(parsed, dict):
                payload = parsed
        except (TypeError, ValueError):
            payload = {}
    if mistake.get("kind") == "writing_fix" or payload.get("original"):
        question = payload.get("original") or ""
        correction = payload.get("better") or payload.get("rule") or ""
        summary = f"{_one_line(question)} → {_one_line(correction)}" if (question and correction) else _one_line(question or correction)
    else:
        question = payload.get("question") or mistake.get("question") or mistake.get("prompt") or payload.get("lesson_title") or mistake.get("title") or ""
        correction = payload.get("why") or mistake.get("correction") or mistake.get("correct_answer") or mistake.get("expected") or ""
        summary = "；".join(_one_line(text) for text in (question, correction) if isinstance(text, str) and text.strip())
    return summary if len(summary) <= 80 else summary[:79] + "…"


def snapshot(conn, language: str, now=None) -> dict:
    now = now or clock.now()
    mode = supervision_mode(conn)
    idle_days = study_idle_days(conn, language, now)
    profile = _learner_profile(conn, language)
    real_study_count = conn.execute(
        f"SELECT count(*) FROM study_events WHERE language = ? AND kind IN ({_STUDY_KINDS})",
        (language,),
    ).fetchone()[0]
    needs_diagnostic = not profile.get("diagnostic_completed_at") and real_study_count < 3
    steps, live_needs_diagnostic = _saved_steps(conn, language, now)
    overview = course.planner.overview(conn, language, now)
    advice = insights.advice(conn, language)
    if steps is None:
        if graph.load_graph(language) is not None:
            plan = daily.compute_steps(conn, language, now)
            steps, live_needs_diagnostic = plan["steps"], plan["needs_diagnostic"]
        else:
            steps = _legacy_steps(insights.today(conn, language), overview["next"])
    done_count = sum(bool(step.get("done")) for step in steps)
    total_count = len(steps)
    all_done = bool(steps) and done_count == total_count
    pending = next((step for step in steps if not step.get("done")), None)
    next_step = _step_details(pending) if pending else None
    running_lesson = overview["lesson"]
    weak_types = advice["weak_types"]
    weak_skills = profile.get("weak_skills")
    weakest_label = weak_types[0]["label"] if weak_types else ""
    if not weakest_label and isinstance(weak_skills, list) and weak_skills and isinstance(weak_skills[0], str):
        weakest_label = weak_skills[0]
    recent_mistake = _recent_mistake(conn, language, now)

    diagnostic_next = (needs_diagnostic and overview["active"] if live_needs_diagnostic is None
                       else pending is not None and pending["id"] == "diagnostic")
    if live_needs_diagnostic is not None:
        needs_diagnostic = live_needs_diagnostic
    if diagnostic_next:
        next_move = dict(move="diagnostic", action="[do:diagnostic]", minutes=5, title="5 分钟水平摸底")
        if live_needs_diagnostic is not None:
            next_move.update(minutes=next_step["minutes"], title=next_step["title"])
    elif running_lesson:
        next_move = dict(move="resume_lesson", action="[do:open course]", minutes=5, title=running_lesson["title"])
    elif all_done:
        next_move = dict(move="celebrate_done", action="", minutes=0, title="")
    else:
        if next_step is None:
            next_step = _step_details({"kind": "reading"})
        next_move = dict(move="daily_step", action="[do:daily]", minutes=next_step["minutes"],
                         title=next_step["title"], subtitle=next_step["subtitle"])

    if next_move["move"] in ("diagnostic", "daily_step") and next_step and next_step.get("rationale"):
        next_move["rationale"] = next_step["rationale"]
    return dict(mode=mode, idle_days=idle_days, profile=profile, real_study_count=real_study_count,
                needs_diagnostic=needs_diagnostic, today_done_count=done_count, today_total_count=total_count,
                all_done=all_done, next_step=next_step, running_lesson=running_lesson,
                weakest_label=weakest_label, recent_mistake=recent_mistake, next_move=next_move)


def prompt_block(conn, language: str, now=None, *, completed_task=None) -> str:
    now = now or clock.now()
    try:
        task = (tblt.active_prompt_block(conn, language) if completed_task is None
                else tblt.active_prompt_block(conn, language, completed=completed_task))
        if task:
            return task
    except Exception:
        _log.warning("Could not build TBLT supervision prompt", exc_info=True)
    goal = course.brief(conn, language, now)
    if supervision_mode(conn) == "off":
        return goal

    snap = snapshot(conn, language, now)
    move = snap["next_move"]
    idle = snap["idle_days"]
    idle_text = "从未学过" if idle is None else "不到一天前" if idle == 0 else f"{idle} 天前"
    progress = f"【学习进度】今天完成 {snap['today_done_count']}/{snap['today_total_count']} 步；上次正式学习：{idle_text}。"
    if snap["weakest_label"]:
        progress += f"薄弱项：{_one_line(snap['weakest_label'])}。"
    if snap["recent_mistake"]:
        progress += f"最近错题：{snap['recent_mistake']}。"

    title = _one_line(move["title"])
    if move["move"] == "celebrate_done":
        recommendation = "夸他完成了今天的学习。"
        tone = "【今日已完成】今天的学习已经全做完了，不用再催学，按你平时性格夸他或陪他聊就行。"
    else:
        rationale = _one_line(move.get("rationale", ""))
        reason = f"，{rationale}" if rationale else ""
        if move["move"] == "diagnostic":
            recommendation = f"开始「{title}」{reason}：{move['action']}"
        else:
            verb = "继续" if move["move"] == "resume_lesson" else "开始"
            subtitle = _one_line(move.get("subtitle", ""))
            detail = f"，{subtitle}" if subtitle else ""
            recommendation = f"{verb}「{title}」（约 {move['minutes']} 分钟）{detail}{reason}：{move['action']}"

        if snap["mode"] == "gentle":
            tone = "【温柔领航】平时自然聊；只要他问该学什么、说想学或拿不定主意，就推荐上面那唯一一步。"
        elif idle is None or idle >= 2:
            tone = "【糖糖督学模式】你依然是糖糖，绝不变成客服或说教老师。但他已经好久没正式学习只顾着摸鱼了，用你自己的脾气（撒娇、嫌弃、闹别扭都行）自然催他一句，把上面那唯一一步抛给他。"
        elif snap["today_done_count"] == 0:
            tone = "【糖糖督学模式】你依然是糖糖，绝不变成客服。今天他还没开张，顺口提一句只花几分钟做上面那一步，别讲大道理。"
        else:
            tone = "【糖糖督学模式】他今天已经学了一半，顺势用你的口吻催他把上面那最后一步收尾。"

    return "\n".join((
        _one_line(goal) if goal else f"【他的学习目标】当前语言：{language}",
        progress,
        f"【此刻唯一推荐动作】{recommendation}",
        tone,
        "【防跑偏死规则】不要自己编造课程名、题型或计划，只能提上面给出的那唯一一步；只要他松口说「好吧」「开始吧」「不知道学什么」「随便你安排」，就立刻单独写一行对应的动作标签（如 [do:daily] 或 [do:diagnostic]）。他聊天卡壳问某个词怎么说时，顺手告诉他并可写 [do:save 词] 帮他存复习卡。",
    ))
