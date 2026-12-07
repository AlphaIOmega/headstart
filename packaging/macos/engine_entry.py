"""PyInstaller entry for headstart-engine inside Headstart.app: the engine (--engine --control, started by
the app) or, with any other arguments, the command-line tool against the app's data folder."""
import sys

from headstart.desktop.main import main

sys.exit(main())
