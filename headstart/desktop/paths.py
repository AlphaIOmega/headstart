"""Where the Windows app keeps things. Call prepare() before anything imports headstart.config, which reads
HEADSTART_HOME once, at import."""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP = "Headstart"


def data_home() -> Path:
    """%LOCALAPPDATA%\\Headstart: private to this Windows user and not synced by OneDrive. HEADSTART_HOME
    overrides it (the build machine's smoke test points it at a scratch folder)."""
    if os.environ.get("HEADSTART_HOME"):
        return Path(os.environ["HEADSTART_HOME"])
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP


def prepare(home: Path | None = None) -> Path:
    home = Path(home or data_home())
    for sub in ("config", "data", "webview"):
        (home / sub).mkdir(parents=True, exist_ok=True)
    os.environ["HEADSTART_HOME"] = str(home)
    os.environ.pop("HEADSTART_CONFIG", None)          # always home\config\config.yaml in the app
    os.environ["HEADSTART_APP"] = "windows"           # service.py and doctor: the tray app runs the engine
    return home


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path:
    """Read-only files shipped with the program (icons)."""
    if frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


def asset(name: str) -> Path:
    p = bundle_dir() / "assets" / name
    return p if p.exists() else Path(__file__).resolve().parent / "assets" / name


def self_command(*args: str) -> list[str]:
    """How to start this program again with `args`: the .exe when installed, else this Python."""
    if frozen():
        return [sys.executable, *args]
    return [sys.executable, "-m", "headstart.desktop", *args]


def sign_in_command() -> str:
    """The Run-key command: the program in quotes, then the arguments. The installer writes exactly
    '"{app}\\Headstart.exe" --background', so the two never fight over the value."""
    import subprocess
    first, *rest = self_command("--background")
    return f'"{first}" ' + subprocess.list2cmdline(rest)


def runtime_file(home: Path) -> Path:
    return home / "data" / "runtime.json"


def log_file(home: Path) -> Path:
    return home / "data" / "headstart.log"


def shell_log_file(home: Path) -> Path:
    return home / "data" / "app.log"
