"""Drawn transport symbols for the Audio Playback bar: play, pause, stop.

Painted, not typed. A character such as U+25B6 depends on the font the
button happens to get and may come out as a colour emoji or not at all, so
the symbols are vector shapes drawn in the theme's text colour at the
screen's pixel density - the same on every Mac. Each icon carries its own
disabled image (the theme's disabled colour), so a disabled button still
shows its symbol, dimmed.
"""

from __future__ import annotations

from PySide6 import QtCore, QtGui

PLAY = "play"
PAUSE = "pause"
STOP = "stop"
KINDS = (PLAY, PAUSE, STOP)

#: Logical size (points) of the symbol beside a button's words.
SIZE = 11


def paint_symbol(painter: QtGui.QPainter, kind: str, rect: QtCore.QRectF,
                 colour: QtGui.QColor) -> None:
    """Draw one symbol filling *rect* (square)."""
    if kind not in KINDS:
        raise ValueError(f"unknown transport symbol {kind!r}")
    painter.save()
    painter.setRenderHint(QtGui.QPainter.Antialiasing)
    painter.setPen(QtCore.Qt.NoPen)
    painter.setBrush(colour)
    w, h = rect.width(), rect.height()
    if kind == PLAY:
        # A right-pointing triangle, optically centred.
        path = QtGui.QPainterPath()
        path.moveTo(rect.left() + 0.16 * w, rect.top() + 0.06 * h)
        path.lineTo(rect.left() + 0.94 * w, rect.top() + 0.50 * h)
        path.lineTo(rect.left() + 0.16 * w, rect.top() + 0.94 * h)
        path.closeSubpath()
        painter.drawPath(path)
    elif kind == PAUSE:
        bar = 0.30 * w
        top, height = rect.top() + 0.08 * h, 0.84 * h
        painter.drawRect(QtCore.QRectF(rect.left() + 0.12 * w, top, bar, height))
        painter.drawRect(QtCore.QRectF(rect.right() - 0.12 * w - bar, top, bar, height))
    else:
        inset = 0.12 * w
        painter.drawRect(rect.adjusted(inset, inset, -inset, -inset))
    painter.restore()


def _pixmap(kind: str, colour: str, size: int, ratio: float) -> QtGui.QPixmap:
    side = max(1, int(round(size * ratio)))
    pixmap = QtGui.QPixmap(side, side)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(QtCore.Qt.transparent)
    painter = QtGui.QPainter(pixmap)
    paint_symbol(painter, kind, QtCore.QRectF(0, 0, size, size), QtGui.QColor(colour))
    painter.end()
    return pixmap


def transport_icon(kind: str, colour: str, disabled_colour: str,
                   size: int = SIZE) -> QtGui.QIcon:
    """The symbol as an icon, sharp at 1x and 2x, with its disabled image."""
    icon = QtGui.QIcon()
    for ratio in (1.0, 2.0):
        icon.addPixmap(_pixmap(kind, colour, size, ratio), QtGui.QIcon.Normal)
        icon.addPixmap(_pixmap(kind, disabled_colour, size, ratio),
                       QtGui.QIcon.Disabled)
    return icon


__all__ = ["KINDS", "PAUSE", "PLAY", "SIZE", "STOP", "paint_symbol",
           "transport_icon"]
