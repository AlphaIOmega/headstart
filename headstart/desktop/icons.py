"""Tray images: the app icon, with a small status dot while starting (amber) or failed (red)."""
from __future__ import annotations

from functools import lru_cache

from . import paths

DOTS = {"busy": (245, 166, 35), "bad": (229, 57, 53)}


@lru_cache(maxsize=None)
def tray_image(state: str = "ok"):
    from PIL import Image, ImageDraw
    img = Image.open(paths.asset("tray.png")).convert("RGBA").resize((64, 64))
    color = DOTS.get(state)
    if color:
        d = ImageDraw.Draw(img)
        d.ellipse([36, 36, 63, 63], fill=(255, 255, 255, 255))
        d.ellipse([40, 40, 59, 59], fill=color + (255,))
    return img
