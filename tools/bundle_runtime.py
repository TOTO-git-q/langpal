"""Assemble self-contained Python 3.12 runtime + Antigravity CLI (agy.exe) into build/runtime/.

No user data, developer .env, or auth credentials are copied.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYBASE = Path(sys.base_prefix)
SITE = ROOT / ".venv" / "Lib" / "site-packages"
DEST_ROOT = ROOT / "build" / "runtime"
DEST_PY = DEST_ROOT / "python"
DEST_AGY = DEST_ROOT / "agy"


def _ignore(directory: str, names: list[str]) -> list[str]:
    ignored = {"__pycache__", "site-packages", "idlelib", "tkinter", "turtledemo", "test", "tests"}
    return [name for name in names if name in ignored or name.endswith((".pyc", ".pyo"))]


def _resolve_agy_source() -> Path:
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe",
    ]
    which = shutil.which("agy") or shutil.which("agy.exe")
    if which:
        candidates.insert(0, Path(which))
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError("agy.exe not found in PATH or %LOCALAPPDATA%\\agy\\bin\\agy.exe")


def main() -> None:
    if DEST_ROOT.exists():
        shutil.rmtree(DEST_ROOT)
    DEST_PY.mkdir(parents=True, exist_ok=True)
    DEST_AGY.mkdir(parents=True, exist_ok=True)

    for name in (
        "python.exe",
        "pythonw.exe",
        "python312.dll",
        "python3.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "LICENSE.txt",
    ):
        src = PYBASE / name
        if src.is_file():
            shutil.copy2(src, DEST_PY / name)

    for folder in ("Lib", "DLLs"):
        shutil.copytree(PYBASE / folder, DEST_PY / folder, ignore=_ignore, dirs_exist_ok=True)

    target_site = DEST_PY / "Lib" / "site-packages"
    target_site.mkdir(parents=True, exist_ok=True)
    excluded_prefixes = (
        "playwright",
        "imageio_ffmpeg",
        "pip",
        "pytest",
        "claude_agent_sdk",
        "deepseek_harness_sdk",
        "deepseek_harness_runtime_bin",
    )
    for item in SITE.iterdir():
        if item.name == "__pycache__" or item.name.startswith(excluded_prefixes) or item.suffix == ".pyc":
            continue
        if item.is_dir():
            shutil.copytree(item, target_site / item.name, ignore=_ignore, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target_site / item.name)

    # Ensure pywin32 / win32crypt works under `python.exe -I` (isolated mode ignores .pth user/site quirks sometimes)
    pywin32_sys = target_site / "pywin32_system32"
    if pywin32_sys.is_dir():
        for dll in pywin32_sys.glob("*.dll"):
            shutil.copy2(dll, DEST_PY / dll.name)

    site_custom = DEST_PY / "Lib" / "sitecustomize.py"
    site_custom.write_text(
        "import os, sys\n"
        "_sp = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'Lib', 'site-packages')\n"
        "for _sub in ('win32', os.path.join('win32', 'lib'), 'Pythonwin'):\n"
        "    _p = os.path.join(_sp, _sub)\n"
        "    if os.path.isdir(_p) and _p not in sys.path:\n"
        "        sys.path.append(_p)\n",
        encoding="utf-8",
    )

    agy_src = _resolve_agy_source()
    shutil.copy2(agy_src, DEST_AGY / "agy.exe")

    total = sum(p.stat().st_size for p in DEST_ROOT.rglob("*") if p.is_file())
    print(f"Bundled runtime ready: {total / 1024**2:.1f} MiB (python={PYBASE}, agy={agy_src})")


if __name__ == "__main__":
    main()
