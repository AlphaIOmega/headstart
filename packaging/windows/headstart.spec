# PyInstaller spec for the Windows app. Run from the repository root (build.ps1 does this):
#   pyinstaller --noconfirm --clean packaging/windows/headstart.spec
#
# Output: dist/Headstart/ with Headstart.exe (windowed: tray + window + engine) and headstart-cli.exe
# (console, for support: `headstart-cli doctor`), sharing one _internal folder.
#
# One-folder, not one-file: a one-file exe unpacks itself to %TEMP% on every start, which is slower and is
# exactly what antivirus heuristics distrust. UPX is off for the same reason.
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parents[1]
sys.path.insert(0, str(ROOT))                  # so collect_submodules can import the headstart package

datas = [
    (str(ROOT / "headstart/web/templates"), "headstart/web/templates"),
    (str(ROOT / "headstart/web/static"), "headstart/web/static"),
    (str(ROOT / "headstart/packs"), "headstart/packs"),
    (str(ROOT / "headstart/desktop/assets"), "assets"),             # paths.asset() looks here first
    (str(ROOT / "headstart/desktop/assets"), "headstart/desktop/assets"),
]
hidden = (collect_submodules("headstart")
          + collect_submodules("uvicorn")             # protocols and loops are chosen by name at runtime
          + ["pystray._win32", "PIL.ImageDraw"]
          # zoneinfo finds tzdata through importlib.resources, which analysis cannot see; naming it runs
          # pyinstaller-hooks-contrib's hook-tzdata, which bundles the zone files (Windows has none of its own).
          + ["tzdata"])
excludes = ["tkinter", "_tkinter", "pytest", "_pytest", "IPython", "matplotlib", "numpy", "PyInstaller"]


def analysis(script):
    return Analysis([str(ROOT / "packaging/windows" / script)], pathex=[str(ROOT)], datas=datas,
                    hiddenimports=hidden, excludes=excludes, noarchive=False, optimize=0)


app = analysis("app_entry.py")
cli = analysis("cli_entry.py")
icon = str(ROOT / "headstart/desktop/assets/headstart.ico")
version = str(ROOT / "build/version_info.txt")
# Python's UTF-8 mode (like `python -X utf8`): files and pipes default to UTF-8 instead of the Windows code
# page, so a job post or resume with characters outside it can never crash a read, write or print.
# The installed-build smoke test (engine --smoke) fails if this is not in effect.
options = [("X utf8", None, "OPTION")]

app_exe = EXE(PYZ(app.pure), app.scripts, options, exclude_binaries=True, name="Headstart", icon=icon,
              version=version, console=False, upx=False, uac_admin=False, uac_uiaccess=False)
cli_exe = EXE(PYZ(cli.pure), cli.scripts, options, exclude_binaries=True, name="headstart-cli", icon=icon,
              version=version, console=True, upx=False, uac_admin=False, uac_uiaccess=False)

COLLECT(app_exe, app.binaries, app.datas, cli_exe, cli.binaries, cli.datas,
        name="Headstart", upx=False)
