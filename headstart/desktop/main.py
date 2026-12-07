"""Entry point of Headstart.exe (Windows) and of headstart-engine inside Headstart.app (Mac).

Mac: the Swift app runs `headstart-engine --engine --control`; any other arguments run the command-line
tool against the app's data folder, for support:  headstart-engine doctor

Windows:

  Headstart.exe                 open Headstart (or bring the running copy's window forward)
  Headstart.exe --background    start in the tray without opening the window (used at sign-in)
  Headstart.exe --quit          ask a running copy to quit, and wait (used by the installer)
  Headstart.exe --remove-firewall-rules   remove phone access's firewall rules if any (the uninstaller)
  Headstart.exe --engine [--parent PID] [--smoke]   the engine process (started by the app itself)
"""
from __future__ import annotations

import os
import sys


def _streams() -> None:
    """A windowed .exe has no console: sys.stdout/stderr are None and any print() would crash."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


def _arg(args: list[str], flag: str) -> str | None:
    if flag in args:
        i = args.index(flag)
        if i + 1 < len(args):
            return args[i + 1]
    return None


def main(argv: list[str] | None = None) -> int:
    _streams()
    args = list(sys.argv[1:] if argv is None else argv)
    if "--engine" in args:
        from .engine import run
        parent = _arg(args, "--parent")
        return run(parent_pid=int(parent) if parent and parent.isdigit() else None, smoke="--smoke" in args,
                   control="--control" in args)
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        from .cli_entry import main as cli_main
        return cli_main(args)
    if sys.platform != "win32":
        print("The Headstart app runs on Windows. On this system use:  headstart run", file=sys.stderr)
        return 2
    if "--quit" in args:
        from .shell import request_quit
        return request_quit()
    if "--remove-firewall-rules" in args:
        from .firewall import remove_if_present
        return remove_if_present()
    from .shell import main as shell_main
    return shell_main(background="--background" in args)


if __name__ == "__main__":
    sys.exit(main())
