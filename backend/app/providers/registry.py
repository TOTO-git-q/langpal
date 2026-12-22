"""Provider 选择与降级切换。业务代码（services/chat.py 等）只 import 这里，不直接实例化 provider。

两个引擎：google（AgyProvider，走 Antigravity CLI `agy acp` 个人 Google 登录，主力）、
chatgpt（ChatGPT 账号登录，providers/chatgpt.py，默认优先负责词卡/句解析/记忆抽取等杂活）。
都懒初始化、进程内单例。库里遗留的 claude/deepseek/custom/codex 当默认的 google，
启动时由 normalize_settings() 写回规范值。
"""

import asyncio
import logging
import time

from ..db import get_conn
from ._settings import get_setting
from .agy import AgyProvider, auth_status as google_auth_status
from .base import LLMProvider

logger = logging.getLogger(__name__)

ENGINES = ("google", "chatgpt")
_DEFAULT_ENGINE = "google"
_LEGACY_ENGINES = ("codex", "claude", "deepseek", "custom")
UTILITY_CHOICES = ("auto", *ENGINES)
FALLBACK_CHOICES = ("enabled", "none")
_FALLBACK_DEFAULT = "enabled"

_primary: AgyProvider | None = None
_chatgpt: LLMProvider | None = None

_session_engine: dict[str, str] = {}
_session_intended: dict[str, str] = {}
_pinned_at: dict[str, float] = {}

_FALLBACK_CHAIN = {
    "google": ("chatgpt",),
    "chatgpt": ("google",),
}

_RETRY_INTENDED_AFTER_SEC = 600.0
_NATIVE_POINTER_ENGINES = frozenset({"google"})


def _get_primary() -> AgyProvider:
    global _primary
    if _primary is None:
        _primary = AgyProvider()
    return _primary


def _get_chatgpt() -> LLMProvider:
    global _chatgpt
    if _chatgpt is None:
        from .chatgpt import ChatGPTProvider

        _chatgpt = ChatGPTProvider()
    return _chatgpt


def _memory_provider(engine: str):
    return {"chatgpt": _chatgpt}.get(engine)


def _provider_for(engine: str) -> LLMProvider:
    if engine == "chatgpt":
        return _get_chatgpt()
    return _get_primary()


def normalize_engine(value: str | None) -> str:
    v = (value or "").strip()
    if v in _LEGACY_ENGINES:
        return _DEFAULT_ENGINE
    return v if v in ENGINES else _DEFAULT_ENGINE


def _chat_engine_setting() -> str:
    return normalize_engine(get_setting("chat_engine", _DEFAULT_ENGINE))


def fallback_enabled() -> bool:
    return get_setting("chat_fallback", _FALLBACK_DEFAULT).strip() != "none"


def normalize_settings() -> None:
    """启动时调用：把遗留的 claude/deepseek/custom/codex 引擎选择写回规范值。"""
    conn = get_conn()
    try:
        rows = dict(conn.execute(
            "SELECT key, value FROM settings WHERE key IN "
            "('engine', 'chat_engine', 'utility_engine', 'listening_subscription', 'vision_engine')"
        ).fetchall())
        fixes = {}
        if rows.get("chat_engine") is not None and rows["chat_engine"] not in ENGINES:
            fixes["chat_engine"] = _DEFAULT_ENGINE
        if rows.get("engine") is not None and rows["engine"] not in ENGINES:
            fixes["engine"] = fixes.get("chat_engine") or normalize_engine(rows.get("chat_engine"))
        if rows.get("utility_engine") is not None and rows["utility_engine"] not in UTILITY_CHOICES:
            fixes["utility_engine"] = "auto"
        if rows.get("listening_subscription") not in (None, "", *ENGINES):
            fixes["listening_subscription"] = ""
        if rows.get("vision_engine") is not None and rows["vision_engine"] not in ("google", "none"):
            fixes["vision_engine"] = "google"
        for key, value in fixes.items():
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))
        if fixes:
            conn.commit()
            logger.info("引擎设置已规范化：%s", fixes)
    finally:
        conn.close()


def _write_settings(engine: str, degraded: bool) -> None:
    conn = get_conn()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('engine', ?)", (engine,)
        )
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('degraded', ?)",
            ("1" if degraded else "0",),
        )
        conn.commit()
    finally:
        conn.close()


def _invalidate_native_pointer(engine: str, session_key: str | None = None) -> None:
    if engine not in _NATIVE_POINTER_ENGINES:
        return
    from ..services import session_pointers

    if session_key is None:
        session_pointers.clear(engine=engine)
    elif session_pointers.parse(session_key) is not None:
        session_pointers.clear(session_key, engine=engine)


async def _forget_in_memory(engine: str, session_key: str) -> None:
    try:
        if engine == "google" and _primary is not None:
            await _primary.forget_session(session_key)
        elif _memory_provider(engine) is not None:
            _memory_provider(engine).forget_session(session_key)
    except Exception:
        logger.warning("丢弃 %s 在会话 %s 上的内存态失败，跳过", engine, session_key, exc_info=True)


def _intended_for(session_key: str) -> str:
    return _session_intended.setdefault(session_key, _chat_engine_setting())


def get_provider(session_key: str, *, is_new_session: bool) -> LLMProvider:
    if is_new_session:
        engine = _chat_engine_setting()
        _session_intended[session_key] = engine
        _session_engine[session_key] = engine
        _pinned_at.pop(session_key, None)
        return _provider_for(engine)

    intended = _intended_for(session_key)
    engine = _session_engine.get(session_key) or intended
    if engine != intended:
        pinned = _pinned_at.get(session_key)
        if (not fallback_enabled() or pinned is None
                or time.monotonic() - pinned >= _RETRY_INTENDED_AFTER_SEC):
            logger.info("会话 %s 重新尝试意向引擎 %s（当前 %s）", session_key, intended, engine)
            _leave_engine_sync(engine, session_key)
            engine = intended
            _pinned_at.pop(session_key, None)
    _session_engine[session_key] = engine
    return _provider_for(engine)


def _leave_engine_sync(engine: str, session_key: str) -> None:
    _invalidate_native_pointer(engine, session_key)
    if engine == "google":
        if _primary is not None:
            try:
                asyncio.get_running_loop().create_task(_primary.forget_session(session_key))
            except RuntimeError:
                pass
        return
    if _memory_provider(engine) is not None:
        _memory_provider(engine).forget_session(session_key)


def _utility_engine() -> str:
    """杂活实际走哪个引擎：auto = 已登录 ChatGPT 就优先走 ChatGPT，否则走 Google。"""
    pref = get_setting("utility_engine", "auto").strip()
    if pref in ENGINES:
        return pref
    try:
        if _get_chatgpt().configured():
            return "chatgpt"
    except Exception:
        pass
    return "google"


def utility_engine_name() -> str:
    return _utility_engine()


def get_utility_provider() -> LLMProvider:
    return _provider_for(_utility_engine())


async def get_vision_describer() -> tuple[str, LLMProvider] | None:
    """当前聊天引擎不支持视觉（如 ChatGPT）时，交给 Google 看图；不想看图设 vision_engine=none。"""
    if get_setting("vision_engine", "google").strip() == "none":
        return None
    provider = _get_primary()
    try:
        ok = await provider.health()
    except Exception:
        ok = False
    return ("google", provider) if ok else None


async def report_failure(session_key: str, error: Exception) -> LLMProvider | None:
    if not fallback_enabled():
        return None
    current = _session_engine.get(session_key, _DEFAULT_ENGINE)
    chain = _FALLBACK_CHAIN.get(current, ("chatgpt",))
    target, provider = None, None
    for candidate in chain:
        logger.warning("引擎 %s 在会话 %s 上失败，尝试切换到 %s：%s", current, session_key, candidate, error)
        option = _provider_for(candidate)
        try:
            ok = await option.health()
        except Exception:
            ok = False
        if ok:
            target, provider = candidate, option
            break
    if target is None:
        logger.error("降级目标 %s 都不可用，会话 %s 没有可用引擎", "/".join(chain), session_key)
        return None
    _invalidate_native_pointer(current, session_key)
    await _forget_in_memory(current, session_key)
    await _forget_in_memory(target, session_key)
    _session_engine[session_key] = target
    _pinned_at[session_key] = time.monotonic()
    _write_settings(target, True)
    return provider


def report_recovery(session_key: str) -> None:
    current = _session_engine.get(session_key)
    if current is not None and current == _intended_for(session_key):
        _pinned_at.pop(session_key, None)
        _write_settings(current, False)


async def drop_persona_sessions(persona_id: int, session_ids: list[int]) -> None:
    keys = [f"p{persona_id}s{sid}" for sid in session_ids]
    for k in keys:
        _session_engine.pop(k, None)
        _session_intended.pop(k, None)
        _pinned_at.pop(k, None)
        _system_fingerprints.pop(k, None)

    if _primary is not None:
        for k in keys:
            try:
                await _primary.forget_session(k)
            except Exception:
                logger.warning("AgyProvider.forget_session(%s) 失败，跳过", k, exc_info=True)
    if _chatgpt is not None:
        for k in keys:
            _chatgpt.forget_session(k)


async def drop_all_live_sessions(old_engine: str | None = None, new_engine: str | None = None) -> None:
    if old_engine:
        _invalidate_native_pointer(old_engine)
    for key, eng in list(_session_engine.items()):
        if eng != old_engine and eng != new_engine:
            _invalidate_native_pointer(eng, key)
    _session_engine.clear()
    _session_intended.clear()
    _pinned_at.clear()

    if _primary is not None:
        try:
            await _primary.drop_all_sessions()
        except Exception:
            logger.warning("AgyProvider.drop_all_sessions() 失败，跳过", exc_info=True)
    if _chatgpt is not None:
        try:
            _chatgpt.drop_all_sessions()
        except Exception:
            logger.warning("ChatGPTProvider.drop_all_sessions() 失败，跳过", exc_info=True)


_system_fingerprints: dict[str, str] = {}


async def sync_system_lore(session_key: str, fingerprint: str) -> bool:
    old = _system_fingerprints.get(session_key)
    _system_fingerprints[session_key] = fingerprint
    if old is None or old == fingerprint:
        return False
    logger.info("会话 %s 的世界书设定变了，下一条消息前重连", session_key)
    for engine in ENGINES:
        await _forget_in_memory(engine, session_key)
    return True


async def rotate_native(session_key: str, engine: str = "google") -> None:
    from ..services import session_pointers

    session_pointers.clear(session_key, engine=engine)
    await _forget_in_memory(engine, session_key)


async def warm_session(session_key: str, system_prompt: str, *, is_new_session: bool) -> bool:
    provider = get_provider(session_key, is_new_session=is_new_session)
    warm = getattr(provider, "warm", None)
    if warm is not None:
        result = warm(session_key, system_prompt)
        if asyncio.iscoroutine(result):
            await result
        return True
    seed = getattr(provider, "_history_for", None)
    if seed is not None:
        seed(session_key, system_prompt)
        return True
    return False


async def refresh_google_clients() -> None:
    """Google 的模型/思考档位改了：只断开内存里打开的会话，不动 session_pointers。"""
    if _primary is not None:
        try:
            await _primary.drop_all_sessions()
        except Exception:
            logger.warning("刷新 Google 常驻会话失败，跳过", exc_info=True)


async def shutdown() -> None:
    if _primary is not None:
        try:
            await _primary.shutdown()
        except Exception:
            logger.warning("关闭 Google ACP 进程失败，跳过", exc_info=True)


def feature_engine(feature: str) -> str:
    if feature == "chat":
        return _chat_engine_setting()
    if feature == "utility":
        return _utility_engine()
    if feature == "listening":
        override = get_setting("listening_subscription").strip()
        return override if override in ENGINES else _chat_engine_setting()
    raise ValueError("Unknown model feature")


def get_feature_engine(feature: str) -> str:
    return feature_engine(feature)


def get_feature_provider(feature: str) -> LLMProvider:
    return _provider_for(feature_engine(feature))


def _chatgpt_status() -> dict:
    try:
        from ..services import workspace_agent_siwc_auth as auth

        meta = auth.safe_metadata()
        return {"configured": bool(meta.get("configured") and meta.get("selected_model")),
                "authorized": meta.get("authorization_state") == "authorized",
                "authorization_state": meta.get("authorization_state"),
                "model": meta.get("selected_model"), "reasoning": meta.get("reasoning_effort")}
    except Exception:
        return {"configured": False, "authorized": False, "authorization_state": "unreadable",
                "model": None, "reasoning": None}


def engines_status() -> dict:
    """GET /engines/status 的内容：只读本地状态 + settings，不做任何网络调用。"""
    conn = get_conn()
    try:
        rows = dict(conn.execute(
            "SELECT key, value FROM settings WHERE key IN ('engine', 'degraded', 'utility_engine')"
        ).fetchall())
    finally:
        conn.close()
    return {
        "google": google_auth_status(),
        "chatgpt": _chatgpt_status(),
        "chat_engine": _chat_engine_setting(),
        "utility_engine": rows.get("utility_engine", "auto"),
        "utility_effective": _utility_engine(),
        "chat_fallback": "enabled" if fallback_enabled() else "none",
        "current_engine": normalize_engine(rows.get("engine") or _chat_engine_setting()),
        "degraded": rows.get("degraded", "0") == "1",
    }
