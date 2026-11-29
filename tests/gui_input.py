"""Real GUI input for tests, delivered through the event loop.

Events are *posted* (QApplication.postEvent), not sent: they wait in the GUI
thread's queue and are handled only when its event loop turns. Seeing one take
effect while a background transfer is parked on an Event shows that the window
handles input during the transfer - no timer tick count or elapsed time is
needed to say so.
"""

from __future__ import annotations

import time

from PySide6 import QtCore, QtGui, QtWidgets


def pump_until(predicate, timeout: float = 20.0, each=None) -> bool:
    """Turn the event loop until *predicate* holds (or *timeout* seconds)."""
    app = QtWidgets.QApplication.instance()
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents(QtCore.QEventLoop.AllEvents, 20)
        if each is not None:
            each()
        time.sleep(0.002)
    return bool(predicate())


def post_text(widget: QtWidgets.QWidget, text: str) -> None:
    """Queue a key press and release for each character of *text*."""
    for char in text:
        key = QtGui.QKeySequence(char)[0].key() if char.strip() else QtCore.Qt.Key_Space
        for kind in (QtCore.QEvent.KeyPress, QtCore.QEvent.KeyRelease):
            QtWidgets.QApplication.postEvent(
                widget, QtGui.QKeyEvent(kind, key, QtCore.Qt.NoModifier, char))


def post_click(widget: QtWidgets.QWidget) -> None:
    """Queue a left-button press and release at the middle of *widget*."""
    local = QtCore.QPointF(widget.rect().center())
    world = QtCore.QPointF(widget.mapToGlobal(widget.rect().center()))
    for kind in (QtCore.QEvent.MouseButtonPress, QtCore.QEvent.MouseButtonRelease):
        buttons = QtCore.Qt.LeftButton if kind == QtCore.QEvent.MouseButtonPress \
            else QtCore.Qt.NoButton
        QtWidgets.QApplication.postEvent(widget, QtGui.QMouseEvent(
            kind, local, world, QtCore.Qt.LeftButton, buttons, QtCore.Qt.NoModifier))
