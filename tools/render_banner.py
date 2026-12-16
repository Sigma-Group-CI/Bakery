#!/usr/bin/env python3
"""
<summary>
Render the README banner, docs/banner.png, from the app icon: the icon on a
tile coloured band with the name and a one line description beside it.

    python3 tools/render_banner.py

The PNG is committed, so nothing at build or run time depends on this script.
Re-run it after changing the icon, the name or the wording.
</summary>
<remarks>
Drawn with QPainter on the offscreen platform plugin, like render_icon.py, so
it needs nothing beyond python3-pyqt6 and no display. The band starts at the
darker stop of the icon's tile gradient and the text is the cream of its
cylinder, so the banner and the icon read as one set. Text uses the desktop's default sans
font as fontconfig resolves it on the machine that renders; the result is a
bitmap, so readers of the README see whatever was rendered here.
</remarks>
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QRectF, QSize, Qt  # noqa: E402  (the environment must be set before Qt loads)
from PyQt6.QtGui import QColor, QFont, QGuiApplication, QImage, QImageReader, QLinearGradient, QPainter  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "icons" / "bakery.svg"
OUT = ROOT / "docs" / "banner.png"
WIDTH, HEIGHT = 1280, 320
ICON = 208
# The band runs from the icon tile's darker stop to a deeper crust, so the icon's own tile stands out on it.
BAND_START, BAND_END = QColor("#a85a1f"), QColor("#5e3110")
CREAM, CREAM_SOFT = QColor("#fff8ea"), QColor("#f6dfbd")
NAME = "Bakery"
TAGLINE = "A SQL Server desktop client for Debian family Linux"
DETAIL = "Queries, table browsing, a visual designer and .bak restore, Docker included"


def icon_image(size: int) -> QImage:
    """
    <summary>The app icon rendered square at the given size by Qt's SVG plugin.</summary>
    <exception cref="RuntimeError">Qt could not read or render the SVG.</exception>
    """
    reader = QImageReader(str(SOURCE))
    reader.setScaledSize(QSize(size, size))
    image = reader.read()
    if image.isNull():
        raise RuntimeError(f"could not render {SOURCE}: {reader.errorString()}")
    return image


def render() -> QImage:
    """<summary>Paint the whole banner: gradient band, icon on the left, name and two lines of text on the right.</summary>"""
    image = QImage(WIDTH, HEIGHT, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    p = QPainter(image)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    band = QLinearGradient(0, 0, WIDTH, HEIGHT)
    band.setColorAt(0, BAND_START)
    band.setColorAt(1, BAND_END)
    p.setBrush(band)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(QRectF(0, 0, WIDTH, HEIGHT), 36, 36)

    margin = (HEIGHT - ICON) / 2
    # A soft shadow under the icon so its own tile separates from the band.
    p.setBrush(QColor(0, 0, 0, 45))
    p.drawRoundedRect(QRectF(margin + 6, margin + 10, ICON - 12, ICON - 12), 40, 40)
    p.drawImage(QRectF(margin, margin, ICON, ICON), icon_image(ICON))

    left = margin * 2 + ICON + 12
    text_width = WIDTH - left - margin
    name_font = QFont()
    name_font.setPixelSize(104)
    name_font.setBold(True)
    p.setFont(name_font)
    p.setPen(CREAM)
    p.drawText(QRectF(left, 46, text_width, 130), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), NAME)

    line_font = QFont()
    line_font.setPixelSize(34)
    p.setFont(line_font)
    p.drawText(QRectF(left, 176, text_width, 46), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
               TAGLINE)
    detail_font = QFont()
    detail_font.setPixelSize(24)
    p.setFont(detail_font)
    p.setPen(CREAM_SOFT)
    p.drawText(QRectF(left, 224, text_width, 40), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
               DETAIL)
    p.end()
    return image


def main() -> int:
    """<summary>Render the banner and write it, printing the path, or fail loudly.</summary>"""
    if not SOURCE.is_file():
        print(f"missing source icon: {SOURCE}", file=sys.stderr)
        return 1
    app = QGuiApplication(sys.argv)  # kept in a name: an unreferenced one is collected before the fonts load
    OUT.parent.mkdir(parents=True, exist_ok=True)
    if not render().save(str(OUT), "PNG"):
        print(f"could not write {OUT}", file=sys.stderr)
        return 1
    print(OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
