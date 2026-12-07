"""Where the desktop apps keep things. Call prepare() before anything imports headstart.config, which reads
HEADSTART_HOME once, at import."""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP = "Headstart"


def is_mac() -> bool:
    return sys.platform == "darwin"


def data_home() -> Path:
    """Windows: %LOCALAPPDATA%\\Headstart, private to this Windows user and not synced by OneDrive.
    Mac: ~/Library/Application Support/Headstart, which iCloud does not sync (Desktop and Documents can be).
    HEADSTART_HOME overrides both (the build machine's smoke test points it at a scratch folder)."""
    if os.environ.get("HEADSTART_HOME"):
        return Path(os.environ["HEADSTART_HOME"])
    if is_mac():
        return Path.home() / "Library" / "Application Support" / APP
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP


# Folders an app opened from Finder does not have on its PATH (it gets /usr/bin:/bin:/usr/sbin:/sbin), where
# AI command tools and the Node they run on are usually installed.
MAC_TOOL_DIRS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.npm-global/bin", "~/.volta/bin",
                 "~/.bun/bin")


def mac_path(current: str) -> str:
    """`current` with MAC_TOOL_DIRS in front, each once, keeping the rest in order."""
    extra = [os.path.expanduser(d) for d in MAC_TOOL_DIRS]
    rest = [d for d in (current or "").split(os.pathsep) if d and d not in extra]
    return os.pathsep.join(extra + rest)


def prepare(home: Path | None = None) -> Path:
    home = Path(home or data_home())
    subs = ("config", "data", "browsers") if is_mac() else ("config", "data", "webview")
    for sub in subs:
        (home / sub).mkdir(parents=True, exist_ok=True)
    os.environ["HEADSTART_HOME"] = str(home)
    os.environ.pop("HEADSTART_CONFIG", None)          # always home/config/config.yaml in the app
    if is_mac():
        os.environ["HEADSTART_APP"] = "mac"           # service.py and doctor: the menu-bar app runs the engine
        try:
            os.chmod(home, 0o700)                     # this person only
        except OSError:
            pass
        os.environ["PATH"] = mac_path(os.environ.get("PATH", ""))
        # Playwright's own Chromium, if the person downloads it (no Chrome or Edge), lives with their data.
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(home / "browsers")
    else:
        os.environ["HEADSTART_APP"] = "windows"       # service.py and doctor: the tray app runs the engine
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
