#!/usr/bin/env python3
"""
<summary>
Render the PNG icon set in icons/ from icons/bakery.svg, so the SVG stays
the single source and the menu entry still gets fixed size bitmaps.

    python3 tools/render_icon.py

Writes icons/bakery-<size>.png for each size in SIZES. The PNGs are committed,
so nothing at build or run time depends on this script.
</summary>
<remarks>
Qt's own SVG image plugin does the rendering, through QImageReader with a
scaled size, which is the same code path the app uses for its window icon,
so what the menu shows matches what the window shows. The offscreen
platform plugin is forced so the script runs without a display. No
rsvg-convert or Inkscape is needed and none is assumed to be installed.
</remarks>
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QSize  # noqa: E402  (the environment must be set before Qt loads)
from PyQt6.QtGui import QGuiApplication, QImageReader  # noqa: E402

ICON_DIR = Path(__file__).resolve().parent.parent / "icons"
SOURCE = ICON_DIR / "bakery.svg"
SIZES = (16, 24, 32, 48, 64, 128, 256)


def render(size: int) -> Path:
    """
    <summary>Render the SVG at one square size and write the PNG beside it.</summary>
    <param name="size">Edge length in pixels.</param>
    <returns>The path written.</returns>
    <exception cref="RuntimeError">Qt could not read or render the SVG.</exception>
    """
    reader = QImageReader(str(SOURCE))
    reader.setScaledSize(QSize(size, size))
    image = reader.read()
    if image.isNull():
        raise RuntimeError(f"could not render {SOURCE}: {reader.errorString()}")
    out = ICON_DIR / f"bakery-{size}.png"
    if not image.save(str(out), "PNG"):
        raise RuntimeError(f"could not write {out}")
    return out


def main() -> int:
    """<summary>Render every size, printing each path, and fail loudly on the first problem.</summary>"""
    if not SOURCE.is_file():
        print(f"missing source icon: {SOURCE}", file=sys.stderr)
        return 1
    QGuiApplication(sys.argv)
    for size in SIZES:
        print(render(size))
    return 0


if __name__ == "__main__":
    sys.exit(main())
