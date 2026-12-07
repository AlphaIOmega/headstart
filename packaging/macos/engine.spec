# PyInstaller spec for the Mac app's engine. Run from the repository root (build.sh does this):
#   pyinstaller --noconfirm --clean --distpath build/macos/dist --workpath build/macos/work packaging/macos/engine.spec
#
# Output: build/macos/dist/engine/ with headstart-engine and its _internal folder. build.sh puts that folder in
# Headstart.app/Contents/Resources/engine/ and signs every Mach-O file in it.
#
# One-folder, not one-file: a one-file program unpacks itself to a temporary folder on every start, which is
# slower and cannot be signed as it runs. Built natively per architecture (an Apple silicon runner and an
# Intel runner), so every library is the architecture it runs on.
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).resolve().parents[1]
sys.path.insert(0, str(ROOT))

datas = [
    (str(ROOT / "headstart/web/templates"), "headstart/web/templates"),
    (str(ROOT / "headstart/web/static"), "headstart/web/static"),
    (str(ROOT / "headstart/packs"), "headstart/packs"),
]
hidden = (collect_submodules("headstart")
          + collect_submodules("uvicorn")              # protocols and loops are chosen by name at runtime
          + ["tzdata"])                                # zoneinfo fallback; macOS has its own zone files too
excludes = ["tkinter", "_tkinter", "pytest", "_pytest", "IPython", "matplotlib", "numpy", "PyInstaller",
            "PIL", "pystray", "webview",              # Windows tray and window only
            "headstart.desktop.winapi", "headstart.desktop.shell", "headstart.desktop.window",
            "headstart.desktop.firewall", "headstart.desktop.icons"]
hidden = [h for h in hidden if h not in excludes]

a = Analysis([str(ROOT / "packaging/macos/engine_entry.py")], pathex=[str(ROOT)], datas=datas,
             hiddenimports=hidden, excludes=excludes, noarchive=False, optimize=0)
# Python's UTF-8 mode: files and pipes default to UTF-8 even when an app opened from Finder has no LANG set.
# The build's smoke test (engine --smoke) fails if this is not in effect.
options = [("X utf8", None, "OPTION")]
exe = EXE(PYZ(a.pure), a.scripts, options, exclude_binaries=True, name="headstart-engine", console=True,
          upx=False, codesign_identity=None, entitlements_file=None, argv_emulation=False)
COLLECT(exe, a.binaries, a.datas, name="engine", upx=False)
