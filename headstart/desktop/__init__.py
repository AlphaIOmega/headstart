"""The Windows app: a tray icon and window around the Headstart engine. See docs/windows-app-design.md.

Nothing in this package may import headstart.config at module level: the data folder has to be chosen
(paths.prepare) before headstart.config reads HEADSTART_HOME.
"""
