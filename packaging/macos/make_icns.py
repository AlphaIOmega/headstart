"""Draws Headstart's Mac app icon (the same tile as Windows, from packaging/windows/make_icons.py) at every
size macOS asks for and packs it into headstart/desktop/assets/headstart.icns with iconutil.
Run from the repository root, with Pillow installed:  python packaging/macos/make_icns.py
The .icns is committed, so builds need neither Pillow nor this script."""
import importlib.util
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("make_icons", ROOT / "packaging/windows/make_icons.py")
make_icons = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make_icons)


def main():
    out = ROOT / "headstart/desktop/assets/headstart.icns"
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "headstart.iconset"
        iconset.mkdir()
        # macOS icons sit on a transparent 1024 canvas with the tile inset (about 10% each side).
        from PIL import Image
        for base in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                px = base * scale
                canvas = Image.new("RGBA", (px, px), (0, 0, 0, 0))
                inner = round(px * 0.80)
                canvas.paste(make_icons.tile(inner), ((px - inner) // 2, (px - inner) // 2))
                name = f"icon_{base}x{base}{'@2x' if scale == 2 else ''}.png"
                canvas.save(iconset / name)
        subprocess.run(["/usr/bin/iconutil", "-c", "icns", str(iconset), "-o", str(out)], check=True)
    print("wrote", out.relative_to(ROOT), out.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
