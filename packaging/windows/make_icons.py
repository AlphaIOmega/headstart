"""Draws Headstart's icon (purple-to-blue rounded tile, white rising chevron) at every size Windows asks for.
Run from the repository root:  python packaging/windows/make_icons.py"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

OUT = Path("headstart/desktop/assets")
A, B = (109, 92, 255), (58, 160, 255)            # --a #6d5cff  →  --b #3aa0ff


def tile(size: int) -> Image.Image:
    s = size * 4                                  # draw large, scale down: smooth edges
    grad = Image.new("RGB", (s, s))
    px = grad.load()
    for y in range(s):
        for x in range(s):
            t = (x + y) / (2 * (s - 1))
            px[x, y] = tuple(round(A[i] + (B[i] - A[i]) * t) for i in range(3))
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=int(s * 0.23), fill=255)
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    img.paste(grad, (0, 0), mask)
    # soft glass highlight across the top
    hi = Image.new("L", (s, s), 0)
    ImageDraw.Draw(hi).ellipse([-s * 0.3, -s * 0.75, s * 1.3, s * 0.42], fill=70)
    hi = hi.filter(ImageFilter.GaussianBlur(s * 0.03))
    white = Image.new("RGBA", (s, s), (255, 255, 255, 0))
    white.putalpha(Image.composite(hi, Image.new("L", (s, s), 0), mask))
    img = Image.alpha_composite(img, white)
    # rising double chevron
    d = ImageDraw.Draw(img)
    w = max(4, int(s * (0.12 if size >= 32 else 0.15)))
    for k, top in enumerate((0.30, 0.52)):
        pts = [(s * 0.24, s * (top + 0.20)), (s * 0.50, s * top), (s * 0.76, s * (top + 0.20))]
        d.line(pts, fill=(255, 255, 255, 255 if k == 0 else 190), width=w, joint="curve")
        for p in (pts[0], pts[2]):
            d.ellipse([p[0] - w / 2, p[1] - w / 2, p[0] + w / 2, p[1] + w / 2], fill=(255, 255, 255, 255 if k == 0 else 190))
    return img.resize((size, size), Image.LANCZOS)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    big = tile(256)
    big.save(OUT / "headstart.png")
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    big.save(OUT / "headstart.ico", sizes=[(n, n) for n in sizes],
             append_images=[tile(n) for n in sizes[:-1]])
    tile(64).save(OUT / "tray.png")
    print("wrote", sorted(p.name for p in OUT.iterdir()))


if __name__ == "__main__":
    main()
