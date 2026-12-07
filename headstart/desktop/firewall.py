"""Phone access: Windows Firewall rules for Headstart.exe, added or removed with one administrator prompt.

On: allow inbound TCP to the dashboard ports on Private networks; block Headstart on Public networks (a
café or airport), even if someone ticks "Public" at a Windows prompt later. Off: both rules removed.
The PowerShell script is passed with -EncodedCommand, so no command line is ever built from strings that
cmd.exe or PowerShell would re-parse; the program path is embedded as a single-quoted PowerShell literal.
"""
from __future__ import annotations

import base64
import os

GROUP = "Headstart"
PORTS = "8765-8784"          # the engine's preferred port and its fallbacks (engine.PORT_RANGE)


def _ps_literal(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def script(on: bool, program: str) -> str:
    lines = [
        "$ErrorActionPreference = 'Stop'",
        "try {",
        f"  Remove-NetFirewallRule -Group {_ps_literal(GROUP)} -ErrorAction SilentlyContinue",
    ]
    if on:
        p = _ps_literal(program)
        lines += [
            f"  New-NetFirewallRule -DisplayName 'Headstart phone access (private networks)' -Group {_ps_literal(GROUP)}"
            f" -Direction Inbound -Action Allow -Program {p} -Protocol TCP -LocalPort {PORTS} -Profile Private | Out-Null",
            f"  New-NetFirewallRule -DisplayName 'Headstart blocked on public networks' -Group {_ps_literal(GROUP)}"
            f" -Direction Inbound -Action Block -Program {p} -Profile Public | Out-Null",
        ]
    lines += ["  exit 0", "} catch {", "  exit 1", "}"]
    return "\n".join(lines)


def encoded(ps: str) -> str:
    return base64.b64encode(ps.encode("utf-16-le")).decode("ascii")


def powershell_exe() -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                        "powershell.exe")


def apply(on: bool, program: str) -> None:
    """Add (on) or remove the rules. Raises winapi.ElevationCancelled if the person declines the prompt,
    RuntimeError if PowerShell reports a failure."""
    from . import winapi
    params = "-NoProfile -NonInteractive -WindowStyle Hidden -EncodedCommand " + encoded(script(on, program))
    code = winapi.run_elevated(powershell_exe(), params)
    if code != 0:
        raise RuntimeError(f"the firewall change failed (PowerShell exit code {code})")


def rules_present() -> bool:
    """Are Headstart's firewall rules there? Reading rules needs no administrator rights."""
    import subprocess

    from ..util import no_window
    ps = f"if (Get-NetFirewallRule -Group {_ps_literal(GROUP)} -ErrorAction SilentlyContinue) {{ exit 0 }} else {{ exit 3 }}"
    try:
        r = subprocess.run([powershell_exe(), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded(ps)],
                           capture_output=True, timeout=60, **no_window())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def remove_if_present() -> int:
    """`Headstart.exe --remove-firewall-rules` (the uninstaller): ask for administrator approval only if
    phone access left rules behind."""
    if not rules_present():
        return 0
    try:
        apply(False, "")
        return 0
    except Exception as e:                 # winapi.ElevationCancelled: the person declined the prompt
        return 1 if type(e).__name__ == "ElevationCancelled" else 2
