"""主引擎：Google Antigravity CLI (`agy acp`)，走本机 `agy.exe` 的个人 Google OAuth 登录。

聊天走 ACP JSON-RPC stdio 常驻会话（`session/new` / `session/resume` / `session/prompt`）：
- 系统提示词在新建会话时通过 `_meta.antigravity.systemPrompt.append` 冻结；后续轮次复用同一
  `sessionId`，原生上下文不重编译。
- 支持多模态识图（`image` content block），支持 `session/request_permission` 自动拒绝以禁止
  任何工具调用/文件读写/命令执行。
- 杂活（`generate_json`）开一次性临时 ACP 会话，优先用轻量模型（`gemini-4-hydrogen-low`），
  用完即 `session/close` 释放。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, AsyncIterator

from jsonschema import ValidationError, validate

from ..db import DATA_DIR
from ..image_utils import EXT_MEDIA_TYPE
from ..services.prompts import current_session_recap
from ._settings import get_setting
from .base import LLMProvider

logger = logging.getLogger(__name__)

POINTER_ENGINE = "google"
_DEFAULT_LIGHT_MODEL = "gemini-4-hydrogen-low"
_FALLBACK_DEFAULT_MODEL = "gemini-4-neon-medium"
_HEALTH_COOLDOWN_SEC = 30.0
_DEFAULT_LEVELS = ("low", "medium", "high", "xhigh", "max")
_VARIANT_RE = re.compile(r"^(?P<base>.+)-(?P<level>low|medium|high|xhigh|max)$")
_LABEL_VARIANT_RE = re.compile(r"\s*\((?:Low|Medium|High|XHigh|Extra|Max)\)\s*$", re.IGNORECASE)
_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)

_NO_TOOLS_GUARD = (
    "\n\n[约束] 这是一场纯文本/图片对话，禁止调用任何工具、禁止运行命令、禁止读写或搜索本地文件。"
    "直接以角色本人身份回复用户即可。"
)
_JSON_SYSTEM_PROMPT = (
    "你只输出一个合法 JSON 对象或数组，不要任何解释文字，不要 markdown 代码块包裹，"
    "不要多余的前后缀。禁止调用任何工具、禁止运行命令、禁止读写文件。"
)


def resolve_agy_exe() -> str | None:
    """定位 agy 可执行文件：LANGPAL_AGY_EXE -> PATH -> %LOCALAPPDATA%\\agy\\bin\\agy.exe。"""
    env_exe = (os.environ.get("LANGPAL_AGY_EXE") or "").strip()
    if env_exe and Path(env_exe).is_file():
        return env_exe
    found = shutil.which("agy") or shutil.which("agy.exe")
    if found and Path(found).is_file():
        return found
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _workdir() -> Path:
    path = DATA_DIR / "agy-workdir"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_google_session_id(session_key: str) -> str | None:
    from ..services import session_pointers
    return session_pointers.get(session_key, POINTER_ENGINE)


def _store_google_session_id(session_key: str, value: str | None) -> None:
    from ..services import session_pointers
    session_pointers.set(session_key, value, POINTER_ENGINE)


def _extract_json(text: str) -> dict:
    raw = (text or "").strip()
    fence = _FENCE_RE.match(raw)
    if fence:
        raw = fence.group(1).strip()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    start, end = raw.find("{"), raw.rfind("}")
    if start != -1 and end != -1 and end > start:
        try:
            parsed = json.loads(raw[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    raise ValueError(f"agy generate_json: 无法从回复中解析出 JSON 对象：{raw[:200]!r}")


# ---------------------------------------------------------------------------
# 模型列表聚合与解析（gemini-4-neon-high -> id='gemini-4-neon', effort='high'）
# ---------------------------------------------------------------------------
_catalog_lock = asyncio.Lock() if False else None  # 懒绑定到运行中事件循环
_variant_map: dict[tuple[str, str | None], str] = {}
_raw_models_cache: list[tuple[str, str]] = []
_default_model_id: str | None = None


def _aggregate_models(
    raw_items: list[dict[str, str]],
    config_options: list[dict[str, Any]] | None = None,
    current_model_id: str | None = None,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str | None], str], str | None]:
    """把 ACP `availableModels`（或 `agy models` 行）聚合为 LangPal 模型目录。"""
    model_defaults: dict[str, str] = {}
    if isinstance(config_options, list):
        thought_opt = next((opt for opt in config_options if opt.get("id") == "thought_level"), None)
        if thought_opt and isinstance(thought_opt.get("currentValue"), str) and current_model_id:
            m = _VARIANT_RE.match(current_model_id)
            if m:
                model_defaults[m.group("base")] = thought_opt["currentValue"]

    grouped: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    vmap: dict[tuple[str, str | None], str] = {}

    for entry in raw_items:
        full_id = (entry.get("modelId") or entry.get("id") or "").strip()
        name = (entry.get("name") or entry.get("label") or full_id).strip()
        if not full_id:
            continue
        m = _VARIANT_RE.match(full_id)
        if m and _LABEL_VARIANT_RE.search(name):
            base_id = m.group("base")
            level = m.group("level")
            base_label = _LABEL_VARIANT_RE.sub("", name).strip() or base_id
            if base_id not in grouped:
                grouped[base_id] = {
                    "id": base_id,
                    "label": base_label,
                    "levels": [],
                    "_seen_levels": set(),
                }
                order.append(base_id)
            bucket = grouped[base_id]
            if level not in bucket["_seen_levels"]:
                bucket["_seen_levels"].add(level)
                bucket["levels"].append({"id": level, "label": level})
            vmap[(base_id, level)] = full_id
            if current_model_id == full_id and base_id not in model_defaults:
                model_defaults[base_id] = level
        else:
            if full_id not in grouped:
                grouped[full_id] = {
                    "id": full_id,
                    "label": name or full_id,
                    "levels": [],
                    "_seen_levels": set(),
                }
                order.append(full_id)
            vmap[(full_id, None)] = full_id

    models: list[dict[str, Any]] = []
    for key in order:
        item = grouped[key]
        levels = item["levels"]
        default_level = model_defaults.get(key)
        if levels:
            if not default_level or not any(l["id"] == default_level for l in levels):
                default_level = "medium" if any(l["id"] == "medium" for l in levels) else levels[0]["id"]
            vmap.setdefault((key, None), vmap[(key, default_level)])
            models.append({
                "id": item["id"],
                "label": item["label"],
                "reasoning": {"levels": levels, "default": default_level, "source": "api"},
            })
        else:
            models.append({"id": item["id"], "label": item["label"]})

    default_base = current_model_id
    if default_base:
        m = _VARIANT_RE.match(default_base)
        if m and m.group("base") in grouped:
            default_base = m.group("base")
    if not default_base or default_base not in grouped:
        default_base = order[0] if order else None
    return models, vmap, default_base


def _cache_catalog(models: list[dict[str, Any]], vmap: dict[tuple[str, str | None], str], default_base: str | None) -> None:
    global _variant_map, _raw_models_cache, _default_model_id
    _variant_map = dict(vmap)
    _raw_models_cache = [(m["id"], m["label"]) for m in models]
    if default_base:
        _default_model_id = default_base


def _resolve_chat_model() -> str:
    v = get_setting("chat_model_google", "").strip()
    if v:
        return v
    if _default_model_id:
        return _default_model_id
    return "gemini-4-neon"


def _resolve_reasoning() -> str:
    return get_setting("chat_reasoning_google", "").strip().lower()


def _resolve_model_id(model: str | None = None, effort: str | None = None) -> str:
    explicit_model = get_setting("chat_model_google", "").strip()
    explicit_effort = get_setting("chat_reasoning_google", "").strip().lower()
    if model is None and effort is None and not explicit_model and not explicit_effort and not _variant_map:
        return _FALLBACK_DEFAULT_MODEL
    base = (model if model is not None else _resolve_chat_model()).strip()
    lvl = (effort if effort is not None else _resolve_reasoning()).strip().lower() or None
    if not base:
        return _FALLBACK_DEFAULT_MODEL
    if (base, lvl) in _variant_map:
        return _variant_map[(base, lvl)]
    if (base, None) in _variant_map and _variant_map[(base, None)] == base:
        return base
    if (base, None) in _variant_map:
        return _variant_map[(base, None)]
    if _VARIANT_RE.match(base) or "orchestrator" in base:
        return base
    if lvl:
        return f"{base}-{lvl}"
    return f"{base}-medium"


# ---------------------------------------------------------------------------
# ACP stdio JSON-RPC 客户端管理
# ---------------------------------------------------------------------------
class AgyError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class AgyAuthRequired(AgyError):
    def __init__(self, message: str = "请先在 设置 › 模型与账号 里登录 Google 账号。"):
        super().__init__("authentication", message)


class _AcpClient:
    """单进程复用的 `agy acp` stdio JSON-RPC 客户端。"""

    def __init__(self, exe_path: str | None = None) -> None:
        self._exe = exe_path
        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._connect_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._next_id = 1
        self._pending: dict[int, asyncio.Future] = {}
        self._session_queues: dict[str, asyncio.Queue] = {}
        self._initialized = False
        self._auth_methods: list[dict[str, Any]] = []

    def _exe_path(self) -> str:
        exe = self._exe or resolve_agy_exe()
        if not exe:
            raise AgyError("not_installed", "未找到 Antigravity CLI (agy.exe)。")
        return exe

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def register_session_queue(self, session_id: str) -> asyncio.Queue:
        q = self._session_queues.get(session_id)
        if q is None:
            q = asyncio.Queue()
            self._session_queues[session_id] = q
        return q

    def clear_session_queue(self, session_id: str) -> None:
        self._session_queues.pop(session_id, None)

    async def ensure_connected(self) -> None:
        if self.is_running() and self._initialized:
            return
        async with self._connect_lock:
            if self.is_running() and self._initialized:
                return
            await self._start_unlocked()

    async def _start_unlocked(self) -> None:
        await self._close_unlocked()
        exe = self._exe_path()
        kwargs: dict[str, Any] = {
            "stdin": asyncio.subprocess.PIPE,
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
            "cwd": str(_workdir()),
            "limit": 16 * 1024 * 1024,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        self._proc = await asyncio.create_subprocess_exec(
            exe, "acp", "--disable-telemetry", **kwargs
        )
        self._reader_task = asyncio.create_task(self._read_loop())
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        try:
            resp = await self.request(
                "initialize",
                {"protocolVersion": 1, "clientCapabilities": {}},
                timeout=30.0,
                ensure_ready=False,
            )
            self._auth_methods = list(resp.get("authMethods") or [])
            self._initialized = True
        except Exception:
            await self._close_unlocked()
            raise

    async def _drain_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text and ("E" == text[:1] or "Failed" in text or "error" in text.lower()):
                    logger.debug("[agy acp stderr] %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("agy acp 非 JSON 输出：%s", line[:200])
                    continue
                if not isinstance(msg, dict):
                    continue
                # 服务端发起的请求（含 id 与 method）：安全拦截（绝不放行任何工具/权限弹窗）
                if "id" in msg and "method" in msg:
                    asyncio.create_task(self._handle_server_request(msg))
                    continue
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut is not None and not fut.done():
                        if "error" in msg and msg["error"] is not None:
                            err = msg["error"]
                            code = err.get("code") if isinstance(err, dict) else -1
                            text = err.get("message") if isinstance(err, dict) else str(err)
                            if code == -32000 or "Authentication required" in str(text):
                                fut.set_exception(AgyAuthRequired())
                            else:
                                fut.set_exception(AgyError(f"rpc_{code}", str(text)))
                        else:
                            fut.set_result(msg.get("result"))
                    continue
                if msg.get("method") == "session/update":
                    params = msg.get("params") or {}
                    sid = params.get("sessionId")
                    if sid and sid in self._session_queues:
                        self._session_queues[sid].put_nowait(params.get("update") or {})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("agy acp reader 异常结束", exc_info=True)
        finally:
            self._initialized = False
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(AgyError("disconnected", "Antigravity ACP 进程已退出。"))
            self._pending.clear()
            for q in list(self._session_queues.values()):
                q.put_nowait({"sessionUpdate": "_eof"})

    async def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        method = msg.get("method")
        if method == "session/request_permission":
            await self._write({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}})
        else:
            await self._write({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported: {method}"}})

    async def _write(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise AgyError("disconnected", "Antigravity ACP 未连接。")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            proc.stdin.write(data)
            await proc.stdin.drain()

    async def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 120.0,
        ensure_ready: bool = True,
    ) -> Any:
        if ensure_ready:
            await self.ensure_connected()
        req_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[req_id] = fut
        try:
            await self._write({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}})
            return await asyncio.wait_for(fut, timeout=timeout)
        except BaseException:
            self._pending.pop(req_id, None)
            raise

    async def close(self) -> None:
        async with self._connect_lock:
            await self._close_unlocked()

    async def _close_unlocked(self) -> None:
        self._initialized = False
        proc = self._proc
        self._proc = None
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        self._reader_task = None
        self._stderr_task = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(AgyError("closed", "Antigravity ACP 已关闭。"))
        self._pending.clear()
        self._session_queues.clear()


# ---------------------------------------------------------------------------
# 进程内登录状态机 & 额度查询
# ---------------------------------------------------------------------------
_auth_state: dict[str, Any] = {
    "state": "unknown",  # unknown | authorized | unauthenticated | pending | not_installed | error
    "error": None,
    "checked_at": 0.0,
}
_login_task: asyncio.Task | None = None
_usage_cache: dict[str, Any] = {"t": 0.0, "data": None}
_USAGE_TTL_SEC = 60.0
_AUTH_CACHE_TTL_SEC = 300.0


def _parse_usage_output(text: str) -> dict[str, Any]:
    groups: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3:
            continue
        group_name, window, pct_str = parts[0], parts[1], parts[2]
        resets = parts[3] if len(parts) >= 4 else None
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", pct_str)
        if not m:
            continue
        rem = float(m.group(1))
        entry = by_name.setdefault(group_name, {"name": group_name})
        low_win = window.lower()
        if "five hour" in low_win or "5 hour" in low_win:
            entry["five_hour_remaining"] = rem
            entry["five_hour_resets"] = resets
        elif "weekly" in low_win or "7 day" in low_win:
            entry["weekly_remaining"] = rem
            entry["weekly_resets"] = resets
        if entry not in groups:
            groups.append(entry)

    gemini = next((g for g in groups if "gemini" in g["name"].lower()), groups[0] if groups else None)
    if not gemini:
        raise ValueError("no usage rows")

    five_rem = gemini.get("five_hour_remaining")
    week_rem = gemini.get("weekly_remaining")
    return {
        "available": True,
        "five_hour_pct": (100.0 - five_rem) if five_rem is not None else None,
        "five_hour_remaining": five_rem,
        "five_hour_resets": gemini.get("five_hour_resets"),
        "seven_day_pct": (100.0 - week_rem) if week_rem is not None else None,
        "seven_day_remaining": week_rem,
        "seven_day_resets": gemini.get("weekly_resets"),
        "groups": groups,
    }


def _parse_models_cli_output(text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.lower().startswith("fetching "):
            continue
        if "\t" in line:
            mid, label = line.split("\t", 1)
            items.append({"modelId": mid.strip(), "name": label.strip()})
    return items


class AgyProvider(LLMProvider):
    """LLMProvider 实现：Google Antigravity (agy acp)。进程内单例。"""

    def __init__(self, *, client: _AcpClient | None = None) -> None:
        self._client = client or _AcpClient()
        self._sessions: dict[str, str] = {}   # session_key -> ACP sessionId
        self._locks: dict[str, asyncio.Lock] = {}
        self._resumed: set[str] = set()
        self._last_failure_at: float = 0.0

    def _note_failure(self) -> None:
        self._last_failure_at = time.monotonic()

    def _lock_for(self, session_key: str) -> asyncio.Lock:
        lock = self._locks.get(session_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_key] = lock
        return lock

    def supports_vision(self) -> bool:
        return get_setting("vision_engine", "google").strip() != "none"

    async def health(self) -> bool:
        if resolve_agy_exe() is None:
            return False
        if _auth_state["state"] == "unauthenticated":
            return False
        if time.monotonic() - self._last_failure_at < _HEALTH_COOLDOWN_SEC:
            return False
        return True

    async def shutdown(self) -> None:
        global _login_task
        if _login_task is not None and not _login_task.done():
            _login_task.cancel()
        _login_task = None
        self._sessions.clear()
        self._resumed.clear()
        await self._client.close()

    async def _close_session_best_effort(self, acp_sid: str) -> None:
        self._client.clear_session_queue(acp_sid)
        if not self._client.is_running():
            return
        try:
            await self._client.request("session/close", {"sessionId": acp_sid}, timeout=5.0, ensure_ready=False)
        except Exception:
            pass

    async def forget_session(self, session_key: str) -> None:
        acp_sid = self._sessions.pop(session_key, None)
        self._resumed.discard(session_key)
        if acp_sid:
            await self._close_session_best_effort(acp_sid)

    async def drop_all_sessions(self) -> None:
        for key in list(self._sessions.keys()):
            await self.forget_session(key)

    async def _ensure_session(self, session_key: str, system_prompt: str) -> str:
        existing = self._sessions.get(session_key)
        if existing and self._client.is_running():
            return existing
        self._sessions.pop(session_key, None)
        resume_id = _load_google_session_id(session_key)
        workdir = str(_workdir())
        if resume_id:
            try:
                res = await self._client.request(
                    "session/resume",
                    {"sessionId": resume_id, "cwd": workdir, "mcpServers": []},
                    timeout=30.0,
                )
                new_sid = (res or {}).get("sessionId") or resume_id
                self._cache_from_session_result(res)
                self._sessions[session_key] = new_sid
                self._resumed.add(session_key)
                _store_google_session_id(session_key, new_sid)
                _auth_state.update(state="authorized", error=None, checked_at=time.monotonic())
                return new_sid
            except AgyAuthRequired:
                _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
                raise
            except Exception as err:
                logger.warning("google 会话 resume 失败，清指针开新会话：%s (%s)", session_key, err)
                _store_google_session_id(session_key, None)

        effective_prompt = system_prompt + _NO_TOOLS_GUARD
        try:
            recap = current_session_recap(session_key)
        except Exception:
            logger.warning("current_session_recap 失败，跳过", exc_info=True)
            recap = ""
        if recap:
            effective_prompt = system_prompt + recap + _NO_TOOLS_GUARD

        try:
            res = await self._client.request(
                "session/new",
                {
                    "cwd": workdir,
                    "mcpServers": [],
                    "_meta": {"antigravity": {"systemPrompt": {"append": effective_prompt}}},
                },
                timeout=30.0,
            )
        except AgyAuthRequired:
            _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
            raise
        except Exception:
            self._note_failure()
            raise

        sid = res["sessionId"]
        self._cache_from_session_result(res)
        self._sessions[session_key] = sid
        self._resumed.discard(session_key)
        _store_google_session_id(session_key, sid)
        _auth_state.update(state="authorized", error=None, checked_at=time.monotonic())
        return sid

    @staticmethod
    def _cache_from_session_result(res: dict[str, Any] | None) -> None:
        if not isinstance(res, dict):
            return
        models_block = res.get("models") or {}
        avail = models_block.get("availableModels")
        if isinstance(avail, list) and avail:
            models, vmap, default_base = _aggregate_models(
                avail,
                config_options=res.get("configOptions"),
                current_model_id=models_block.get("currentModelId"),
            )
            _cache_catalog(models, vmap, default_base)

    async def warm(self, session_key: str, system_prompt: str) -> None:
        async with self._lock_for(session_key):
            await self._ensure_session(session_key, system_prompt)

    async def _set_model(self, acp_sid: str, model_id: str) -> None:
        await self._client.request(
            "session/set_model",
            {"sessionId": acp_sid, "modelId": model_id},
            timeout=15.0,
        )

    @staticmethod
    def _build_prompt_blocks(user_text: str, image_paths: list[str] | None) -> list[dict[str, Any]]:
        blocks: list[dict[str, Any]] = []
        for path in image_paths or ():
            p = Path(path)
            try:
                data = p.read_bytes()
            except OSError:
                logger.warning("agy: 读取图片失败，跳过：%s", path, exc_info=True)
                continue
            ext = p.suffix.lower().lstrip(".")
            mime = EXT_MEDIA_TYPE.get(ext, "image/png")
            blocks.append({
                "type": "image",
                "data": base64.b64encode(data).decode("ascii"),
                "mimeType": mime,
            })
        blocks.append({"type": "text", "text": user_text})
        return blocks

    async def stream_chat(
        self,
        session_key: str,
        system_prompt: str,
        user_text: str,
        image_paths: list[str] | None = None,
    ) -> AsyncIterator[str]:
        async with self._lock_for(session_key):
            sid = await self._ensure_session(session_key, system_prompt)
            explicit_model = get_setting("chat_model_google", "").strip()
            explicit_effort = get_setting("chat_reasoning_google", "").strip().lower()
            try:
                if explicit_model or explicit_effort or _variant_map:
                    chosen_model = _resolve_model_id()
                    try:
                        await self._set_model(sid, chosen_model)
                    except AgyAuthRequired:
                        raise
                    except AgyError as err:
                        logger.warning("google 切换模型 %s 失败，沿用会话默认模型：%s", chosen_model, err)
                queue = self._client.register_session_queue(sid)
                blocks = self._build_prompt_blocks(user_text, image_paths)
                prompt_task = asyncio.create_task(
                    self._client.request(
                        "session/prompt",
                        {"sessionId": sid, "prompt": blocks},
                        timeout=180.0,
                    )
                )
                while True:
                    if prompt_task.done() and queue.empty():
                        break
                    get_task = asyncio.create_task(queue.get())
                    done, _ = await asyncio.wait(
                        {prompt_task, get_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if get_task in done:
                        update = get_task.result()
                        ut = update.get("sessionUpdate")
                        if ut == "agent_message_chunk":
                            content = update.get("content") or {}
                            piece = content.get("text") if isinstance(content, dict) else ""
                            if piece:
                                yield piece
                        elif ut == "_eof" and not prompt_task.done():
                            break
                    else:
                        get_task.cancel()
                        try:
                            await get_task
                        except asyncio.CancelledError:
                            pass
                # 把末尾排进队列的 chunk 全部吐完
                while not queue.empty():
                    update = queue.get_nowait()
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        content = update.get("content") or {}
                        piece = content.get("text") if isinstance(content, dict) else ""
                        if piece:
                            yield piece
                await prompt_task
            except AgyAuthRequired:
                _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
                await self.forget_session(session_key)
                raise
            except Exception:
                self._note_failure()
                if session_key in self._resumed:
                    _store_google_session_id(session_key, None)
                await self.forget_session(session_key)
                raise

    async def run_oneshot(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image_blocks: list[dict[str, Any]] | None = None,
        model_id: str | None = None,
        timeout: float = 100.0,
    ) -> str:
        """一次性的隔离 ACP 会话：发一轮后立即关闭，用于杂活 JSON 或课程管家提案。"""
        workdir = str(_workdir())
        try:
            res = await self._client.request(
                "session/new",
                {
                    "cwd": workdir,
                    "mcpServers": [],
                    "_meta": {"antigravity": {"systemPrompt": {"append": system_prompt}}},
                },
                timeout=30.0,
            )
        except AgyAuthRequired:
            _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
            raise
        sid = res["sessionId"]
        self._cache_from_session_result(res)
        _auth_state.update(state="authorized", error=None, checked_at=time.monotonic())
        queue = self._client.register_session_queue(sid)
        chunks: list[str] = []
        try:
            chosen = model_id or self._pick_utility_model_id()
            await self._set_model(sid, chosen)
            prompt_blocks: list[dict[str, Any]] = list(image_blocks or ())
            prompt_blocks.append({"type": "text", "text": user_text})
            await self._client.request(
                "session/prompt",
                {"sessionId": sid, "prompt": prompt_blocks},
                timeout=timeout,
            )
            while not queue.empty():
                update = queue.get_nowait()
                if update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content") or {}
                    if isinstance(content, dict) and isinstance(content.get("text"), str):
                        chunks.append(content["text"])
            return "".join(chunks)
        except AgyAuthRequired:
            _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
            raise
        except Exception:
            self._note_failure()
            raise
        finally:
            await self._close_session_best_effort(sid)

    @staticmethod
    def _pick_utility_model_id() -> str:
        if ("gemini-4-hydrogen", "low") in _variant_map:
            return _variant_map[("gemini-4-hydrogen", "low")]
        if _raw_models_cache:
            return _resolve_model_id(_raw_models_cache[-1][0], "low")
        return _DEFAULT_LIGHT_MODEL

    async def generate_json(self, prompt: str, schema: dict) -> dict:
        full_prompt = (
            f"{prompt}\n\n"
            f"请严格按下面 JSON Schema 只返回一个合法 JSON 对象，不要包含 Markdown 代码块：\n"
            f"{json.dumps(schema, ensure_ascii=False)}"
        )
        text = await self.run_oneshot(
            system_prompt=_JSON_SYSTEM_PROMPT,
            user_text=full_prompt,
            model_id=self._pick_utility_model_id(),
            timeout=90.0,
        )
        result = _extract_json(text)
        validate(result, schema)
        return result

    async def list_models(self) -> list[dict[str, Any]]:
        """通过 ACP session/new（必要时兜底 `agy models`）读取当前账号可用模型。"""
        workdir = str(_workdir())
        try:
            res = await self._client.request(
                "session/new",
                {"cwd": workdir, "mcpServers": []},
                timeout=25.0,
            )
            sid = res.get("sessionId")
            try:
                models_block = res.get("models") or {}
                models, vmap, default_base = _aggregate_models(
                    models_block.get("availableModels") or [],
                    config_options=res.get("configOptions"),
                    current_model_id=models_block.get("currentModelId"),
                )
                _cache_catalog(models, vmap, default_base)
                _auth_state.update(state="authorized", error=None, checked_at=time.monotonic())
                return models
            finally:
                if sid:
                    await self._close_session_best_effort(sid)
        except AgyAuthRequired:
            _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
            raise
        except Exception:
            # 兜底尝试 CLI `agy models`
            exe = resolve_agy_exe()
            if not exe:
                raise AgyError("not_installed", "未找到 Antigravity CLI (agy.exe)。")
            proc = await asyncio.create_subprocess_exec(
                exe, "models",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=20.0)
            if proc.returncode != 0:
                msg = (err or out).decode("utf-8", errors="replace").strip()
                if "auth" in msg.lower() or "login" in msg.lower():
                    _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
                    raise AgyAuthRequired()
                raise AgyError("catalog", msg or "无法读取 Google (Antigravity) 模型列表。")
            raw = _parse_models_cli_output(out.decode("utf-8", errors="replace"))
            models, vmap, default_base = _aggregate_models(raw)
            _cache_catalog(models, vmap, default_base)
            return models

    async def probe_auth(self) -> dict[str, Any]:
        """主动通过 ACP session/new 确认当前 Google 账号是否已登录，不会自动打开浏览器。"""
        if resolve_agy_exe() is None:
            _auth_state.update(state="not_installed", error="未找到 agy.exe", checked_at=time.monotonic())
            return auth_status(probe=False)
        if _login_task is not None and not _login_task.done():
            _auth_state["state"] = "pending"
            return auth_status(probe=False)
        try:
            await self.list_models()
            _auth_state.update(state="authorized", error=None, checked_at=time.monotonic())
        except AgyAuthRequired:
            _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
        except Exception as err:
            _auth_state.update(state="error", error=str(err), checked_at=time.monotonic())
        return auth_status(probe=False)

    async def start_login(self) -> dict[str, Any]:
        """启动个人 Google OAuth 浏览器登录（ACP `authenticate` methodId='oauth-personal'）。"""
        global _login_task
        if resolve_agy_exe() is None:
            _auth_state.update(state="not_installed", error="未找到 agy.exe", checked_at=time.monotonic())
            raise AgyError("not_installed", "未找到 Antigravity CLI (agy.exe)。")
        if _login_task is not None and not _login_task.done():
            return auth_status(probe=False)
        await self._client.ensure_connected()
        _auth_state.update(state="pending", error=None, checked_at=time.monotonic())

        async def _run() -> None:
            try:
                await self._client.request(
                    "authenticate",
                    {"methodId": "oauth-personal"},
                    timeout=300.0,
                )
                _auth_state.update(state="authorized", error=None, checked_at=time.monotonic())
                try:
                    await self.list_models()
                except Exception:
                    pass
            except asyncio.CancelledError:
                if _auth_state["state"] == "pending":
                    _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
                raise
            except Exception as err:
                _auth_state.update(state="error", error=str(err), checked_at=time.monotonic())

        _login_task = asyncio.create_task(_run())
        return {**auth_status(probe=False), "expires_in": 300}

    async def cancel_login(self) -> dict[str, Any]:
        global _login_task
        if _login_task is not None and not _login_task.done():
            _login_task.cancel()
            try:
                await _login_task
            except (asyncio.CancelledError, Exception):
                pass
        _login_task = None
        await self._client.close()
        _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
        return auth_status(probe=False)

    async def logout(self) -> dict[str, Any]:
        global _login_task
        if _login_task is not None and not _login_task.done():
            _login_task.cancel()
            _login_task = None
        await self.drop_all_sessions()
        from ..services import session_pointers
        session_pointers.clear(engine=POINTER_ENGINE)
        if resolve_agy_exe() is not None:
            try:
                await self._client.request("auth/logout", {}, timeout=15.0)
            except Exception as err:
                logger.warning("agy auth/logout 返回异常：%s", err)
        await self._client.close()
        _usage_cache.update(t=0.0, data=None)
        _auth_state.update(state="unauthenticated", error=None, checked_at=time.monotonic())
        return auth_status(probe=False)

    async def test_connection(self) -> dict[str, Any]:
        models = await self.list_models()
        return {"ok": True, "models": len(models), "model": _resolve_chat_model()}

    async def usage(self) -> dict[str, Any]:
        now = time.time()
        if _usage_cache["data"] is not None and now - _usage_cache["t"] < _USAGE_TTL_SEC:
            return _usage_cache["data"]
        exe = resolve_agy_exe()
        if not exe:
            return {"available": False}
        try:
            proc = await asyncio.create_subprocess_exec(
                exe, "usage",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=20.0)
            if proc.returncode != 0:
                raise RuntimeError((err or out).decode("utf-8", errors="replace").strip())
            data = _parse_usage_output(out.decode("utf-8", errors="replace"))
            _usage_cache.update(t=now, data=data)
            return data
        except Exception:
            if _usage_cache["data"] is not None:
                return _usage_cache["data"]
            return {"available": False}


def auth_status(*, probe: bool = False) -> dict[str, Any]:
    """返回当前内存中缓存的 Google (Antigravity) 登录状态；不主动发网络请求。"""
    exe = resolve_agy_exe()
    if exe is None:
        state = "not_installed"
    elif _login_task is not None and not _login_task.done():
        state = "pending"
    else:
        state = _auth_state["state"]
        if state == "unknown":
            state = "unknown"
    return {
        "installed": exe is not None,
        "available": exe is not None and state != "unauthenticated" and state != "not_installed",
        "authorized": state == "authorized",
        "authorization_state": state,
        "error": _auth_state.get("error"),
        "model": _resolve_chat_model(),
        "reasoning": _resolve_reasoning() or None,
    }
