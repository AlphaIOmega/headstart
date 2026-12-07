"""Entry point of headstart-cli.exe: the command-line tool, pointed at the app's data folder.
For support:  headstart-cli doctor"""
from __future__ import annotations

import sys


def main() -> None:
    from . import paths
    paths.prepare()
    from ..cli import main as cli_main
    cli_main()


if __name__ == "__main__":
    sys.exit(main())
