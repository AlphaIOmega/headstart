"""The command-line tool, pointed at the desktop app's data folder. For support:
  Windows:  headstart-cli doctor
  Mac:      /Applications/Headstart.app/Contents/Resources/engine/headstart-engine doctor
"""
from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> int:
    from . import paths
    paths.prepare()
    if paths.is_mac():
        # The settings' secrets are sealed with the app's Keychain key. Read it with the `security` tool;
        # macOS asks the person first, because that tool is not Headstart. Without it, secrets read as blank
        # and new secrets cannot be saved from here (secretbox.SecretsUnavailable).
        from .macsecrets import load_from_keychain
        service = os.environ.get("HEADSTART_KEYCHAIN_SERVICE") or "Headstart settings key"
        if not load_from_keychain(service):
            print("Note: the Headstart settings key was not read from the Keychain, so saved secrets "
                  "(AI key, passwords) read as blank here.", file=sys.stderr)
    from ..cli import main as cli_main
    try:
        cli_main(args=argv, prog_name="headstart-engine" if paths.is_mac() else "headstart-cli",
                 standalone_mode=True)
    except SystemExit as e:
        return int(e.code or 0) if not isinstance(e.code, str) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
