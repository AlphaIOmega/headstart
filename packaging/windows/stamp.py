"""Before a build: write headstart/desktop/build_info.py (which repository the update check asks, and the
commit) and build/version_info.txt (the version shown in the .exe's Properties). Values are checked, so a
strange environment variable cannot inject code into build_info.py.

  python packaging/windows/stamp.py --repo owner/name --commit <sha>
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="")
    ap.add_argument("--commit", default="")
    a = ap.parse_args()
    from headstart import __version__
    if not re.fullmatch(r"\d+\.\d+\.\d+", __version__):
        raise SystemExit(f"version {__version__!r} is not MAJOR.MINOR.PATCH")
    repo = a.repo if re.fullmatch(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}", a.repo or "") else ""
    commit = a.commit if re.fullmatch(r"[0-9a-f]{7,40}", a.commit or "") else ""
    if a.repo and not repo:
        raise SystemExit(f"refusing odd repository name {a.repo!r}")
    (ROOT / "headstart/desktop/build_info.py").write_text(
        '"""Written by packaging/windows/stamp.py at build time."""\n'
        f"REPO = {repo!r}\nCOMMIT = {commit!r}\n", encoding="utf-8")
    nums = tuple(int(x) for x in __version__.split(".")) + (0,)
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    (build / "version_info.txt").write_text(f"""VSVersionInfo(
  ffi=FixedFileInfo(filevers={nums}, prodvers={nums}, mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,
                    subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Headstart'),
      StringStruct('FileDescription', 'Headstart job search'),
      StringStruct('FileVersion', '{__version__}'),
      StringStruct('InternalName', 'Headstart'),
      StringStruct('OriginalFilename', 'Headstart.exe'),
      StringStruct('ProductName', 'Headstart'),
      StringStruct('ProductVersion', '{__version__}')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""", encoding="utf-8")
    print(f"stamped {__version__} repo={repo or '(none: update check off)'} commit={commit[:12] or '-'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
