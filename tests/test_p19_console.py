"""Preview 19 console changes, in the real window.

* Audio Playback: a drawn play symbol beside "Play selected", standing by
  and while playing; pause beside Pause and play beside Resume; a square
  beside Stop; no "continues with newer transmissions" - while playback
  still continues with them.
* Yellow message times and TIME heading (with its zone); the app's teal for
  the SESSIONS, INPUT and LOCAL ENGINES headings and the live INPUT spectrum.
* Local Engines: complete files read "Installed" - not "Installed, not
  tested" - without playback, translation or a new readiness verdict;
  missing, failed and checking states keep their own words.

Synthetic rows and a scripted player: nothing reaches the speakers.
"""

from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtGui, QtWidgets  # noqa: E402

from test_alpha5_playback import pump  # noqa: E402
from test_continuous_playback_window import Rig  # noqa: E402


@pytest.fixture(scope="module")
def qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def rig(qt_app, config, store, tmp_path):
    made = Rig(qt_app, config, store, tmp_path)
    yield made
    made.close()


def _image(kind, side=44):
    from babelfishr.ui.transport_icons import paint_symbol

    image = QtGui.QImage(side, side, QtGui.QImage.Format_ARGB32)
    image.fill(QtCore.Qt.transparent)
    painter = QtGui.QPainter(image)
    paint_symbol(painter, kind, QtCore.QRectF(0, 0, side, side), QtGui.QColor("#FFFFFF"))
    painter.end()
    return image


def _ink(image, fx, fy):
    return QtGui.QColor(image.pixelColor(int(fx * image.width()),
                                         int(fy * image.height()))).alpha() > 128


# ---- the symbols themselves ----------------------------------------------------

def test_the_drawn_symbols_have_their_shapes():
    play, pause, stop = _image("play"), _image("pause"), _image("stop")
    # Play: a triangle pointing right.
    assert _ink(play, 0.30, 0.50) and _ink(play, 0.80, 0.50)
    assert not _ink(play, 0.85, 0.12) and not _ink(play, 0.85, 0.88)
    # Pause: two bars with a gap between them.
    assert _ink(pause, 0.25, 0.50) and _ink(pause, 0.75, 0.50)
    assert not _ink(pause, 0.50, 0.50)
    # Stop: a filled square.
    for fx, fy in ((0.5, 0.5), (0.2, 0.2), (0.8, 0.2), (0.2, 0.8), (0.8, 0.8)):
        assert _ink(stop, fx, fy), (fx, fy)
    assert not _ink(stop, 0.04, 0.04)
    with pytest.raises(ValueError):
        _image("record")


def test_a_disabled_symbol_is_still_visible():
    from babelfishr.ui.transport_icons import transport_icon

    icon = transport_icon("play", "#E6ECEE", "#7A898E")
    for mode in (QtGui.QIcon.Normal, QtGui.QIcon.Disabled):
        image = icon.pixmap(QtCore.QSize(11, 11), mode).toImage()
        inked = [image.pixelColor(x, y) for x in range(image.width())
                 for y in range(image.height()) if image.pixelColor(x, y).alpha() > 128]
        assert inked, f"no symbol drawn in mode {mode}"
    disabled = icon.pixmap(QtCore.QSize(11, 11), QtGui.QIcon.Disabled).toImage()
    centre = disabled.pixelColor(disabled.width() // 2, disabled.height() // 2)
    assert abs(centre.red() - 0x7A) < 30, "the disabled symbol is the theme's disabled colour"


# ---- the bar ----------------------------------------------------------------------

def test_play_selected_keeps_its_symbol_standing_by_and_while_playing(rig):
    w = rig.window
    w.timeline.select("t0")
    pump(rig.qt)
    button = w.selected_play_button
    assert button.text() == "Play selected" and "▶" not in button.text()
    assert not button.icon().isNull() and button.isEnabled()          # standing by
    button.click()
    pump(rig.qt)
    assert rig.controller.owner == "t0"
    assert button.text() == "Play selected" and not button.icon().isNull()  # active
    assert not button.isEnabled()
    w.timeline.select("t3")                                           # another row
    pump(rig.qt)
    assert button.text() == "Play selected" and button.isEnabled()
    assert not button.icon().isNull()


def test_pause_resume_and_stop_carry_their_symbols(rig):
    w = rig.window
    assert not w.playback_stop_button.icon().isNull()
    rig.play("t0")
    assert w.playback_pause_button.text() == "Pause"
    assert w.playback_pause_button.property("symbol") == "pause"
    assert not w.playback_pause_button.icon().isNull()
    w.playback_pause_button.click()
    pump(rig.qt)
    assert w.playback_pause_button.text() == "Resume"
    assert w.playback_pause_button.property("symbol") == "play"
    w.playback_pause_button.click()
    pump(rig.qt)
    assert w.playback_pause_button.text() == "Pause"
    assert w.playback_pause_button.property("symbol") == "pause"
    w.playback_stop_button.click()
    pump(rig.qt, 20)
    assert rig.controller.owner is None and not w.sequence.active
    assert not w.playback_stop_button.icon().isNull()


def test_the_line_no_longer_says_it_continues_but_playback_still_does(rig):
    w = rig.window
    rig.play("t0")
    assert w.sequence.active
    assert w.playback_line.text().startswith("Playing")
    assert "continues" not in w.playback_line.text()
    assert "newer transmission" not in w.playback_line.text()
    rig.finish()
    assert rig.loads()[-1] == rig.path("t3"), "playback no longer continued"
    assert "continues" not in w.playback_line.text()


def test_the_symbols_follow_the_appearance(rig):
    from babelfishr.ui import theme

    w = rig.window
    before = w._transport_icons
    w._apply_transport_icons()
    assert w._transport_icons is not before
    image = w._transport_icons["stop"].pixmap(QtCore.QSize(11, 11)).toImage()
    centre = image.pixelColor(image.width() // 2, image.height() // 2)
    text = QtGui.QColor(theme.tokens(w)["text"])
    assert abs(centre.red() - text.red()) < 30 and abs(centre.blue() - text.blue()) < 30


# ---- colours -------------------------------------------------------------------------

def _foreground(widget):
    widget.ensurePolished()
    return widget.palette().color(QtGui.QPalette.WindowText).name().upper()


def test_times_and_the_time_heading_are_yellow(rig):
    from babelfishr.ui import theme

    w = rig.window
    yellow = theme.tokens(w)["timestamp"].upper()
    assert w.time_heading.objectName() == "timeHeading"
    assert _foreground(w.time_heading) == yellow
    bubble = w.timeline.bubble("t0")
    assert _foreground(bubble.time_label) == yellow


def test_the_zone_heading_is_yellow_too(qt_app, config, store, tmp_path):
    from babelfishr import timefmt
    from babelfishr.ui import theme

    config.display.timezone = "utc"
    made = Rig(qt_app, config, store, tmp_path)
    try:
        w = made.window
        w._on_utc_zone_text("UTC-07:00")
        assert w.time_heading.text() == "TIME (UTC-07:00)"
        assert _foreground(w.time_heading) == theme.tokens(w)["timestamp"].upper()
    finally:
        made.close()
        timefmt.set_display_zone("local")


def test_sessions_input_and_local_engines_headings_are_teal(rig):
    from babelfishr.ui import theme

    w = rig.window
    teal = theme.tokens(w)["teal"].upper()
    headers = {label.text(): label for label in w.findChildren(QtWidgets.QLabel)
               if label.objectName() == "sectionHeader"}
    for title in ("SESSIONS", "INPUT", "LOCAL ENGINES"):
        assert title in headers, sorted(headers)
        assert _foreground(headers[title]) == teal, title


@pytest.mark.parametrize("dark", [True, False])
def test_the_yellow_and_teal_are_legible_and_distinct(dark):
    from babelfishr.ui.theme import CONSOLE, DAYLIGHT, STATUS_DARK, STATUS_LIGHT

    t = CONSOLE if dark else DAYLIGHT
    status = STATUS_DARK if dark else STATUS_LIGHT

    def luminance(colour):
        rgb = [int(colour.lstrip("#")[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        rgb = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]

    def contrast(a, b):
        a, b = luminance(a), luminance(b)
        return (max(a, b) + 0.05) / (min(a, b) + 0.05)

    for ground in (t["window"], t["surface"], t["surface_raised"], t["selected_bg"]):
        assert contrast(t["timestamp"], ground) >= 4.5, (t["timestamp"], ground)
        assert contrast(t["teal"], ground) >= 4.5, (t["teal"], ground)
    red, green, blue = (int(t["timestamp"].lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
    assert red > blue and green > blue, "the times are yellow"
    assert t["timestamp"] != status["working"], "a time must not read as a warning"
    # The existing teal: the accent in dark appearance, the band in daylight.
    assert t["teal"] == (t["accent"] if dark else t["band"])


def test_the_input_spectrum_is_drawn_in_teal(qt_app):
    from babelfishr.audio.spectrum import SpectrumAnalyzer
    from babelfishr.testing import tone
    from babelfishr.ui import theme
    from babelfishr.ui.widgets import SpectrumWidget

    analyzer = SpectrumAnalyzer()
    analyzer.feed(tone(0.1, 1000.0, 48_000, -6.0), 48_000)
    widget = SpectrumWidget()
    widget.resize(260, 120)
    widget.set_reading(0.5, 0.7, False, 0, spectrum=analyzer.frame())
    image = widget.grab().toImage()
    teal = QtGui.QColor(theme.tokens(widget)["spectrum"])

    def near(colour, target):
        return all(abs(a - b) <= 8 for a, b in zip(
            (colour.red(), colour.green(), colour.blue()),
            (target.red(), target.green(), target.blue())))

    bars = sum(1 for x in range(image.width()) for y in range(image.height())
               if near(image.pixelColor(x, y), teal))
    assert bars > 20, "no teal bars drawn"
    orange = QtGui.QColor("#FF9F43")
    assert not any(near(image.pixelColor(x, y), orange)
                   for x in range(image.width()) for y in range(image.height()))


# ---- Local Engines ----------------------------------------------------------------------

def _installed(directory):
    directory.mkdir(parents=True)
    for name in ("config.json", "model.bin", "tokenizer.json"):
        (directory / name).write_bytes(b"fixture")


@pytest.mark.parametrize("integrity,word", [
    ("VERIFIED", "Installed"), ("UNVERIFIED", "Installed"),
    ("CHANGED", "Changed since verified"), ("MISMATCH", "Checksum mismatch")])
def test_the_model_picker_says_installed_for_complete_files(
        qt_app, app, tmp_path, monkeypatch, integrity, word):
    from babelfishr.model_integrity import Integrity
    from babelfishr.ui import local_engines

    app.config.app_home = str(tmp_path / "home")
    _installed(app.whisper_model_directory("medium"))
    incomplete = app.whisper_model_directory("large-v3")
    incomplete.mkdir(parents=True)
    (incomplete / "model.bin").write_bytes(b"partial")
    monkeypatch.setattr(local_engines, "integrity_state",
                        lambda directory, name: (getattr(Integrity, integrity), "record"))
    box = local_engines.WhisperModelPicker(app)
    text = box.itemText(box.findData("medium"))
    assert text.endswith(f"· {word}"), text
    assert "not tested" not in text and "unverified" not in text
    tip = box.model().item(box.findData("medium")).toolTip()
    assert "Checksums:" in tip
    assert "Not installed" in box.itemText(box.findData("small"))        # missing
    assert "Incomplete" in box.itemText(box.findData("large-v3"))        # missing parts


def test_complete_files_read_installed_without_a_new_verdict(qt_app, rig):
    from test_checking_settles import untested_report

    w = rig.window
    w._readiness_request = object()      # no check still running may answer
    report = untested_report()
    assert report.field_ready_unknown and not report.field_ready
    w._render_readiness(report)
    assert w.ready_badge.text() == "✓ Installed"
    assert "not test-run" in w.ready_badge.accessibleDescription()
    # Playback changes nothing about it, and nothing else is claimed.
    rig.play("t0")
    rig.finish()
    assert w.ready_badge.text() == "✓ Installed"
    assert "Ready" not in w.ready_badge.text()


def test_checking_and_unfinished_states_keep_their_words(qt_app, rig, monkeypatch):
    from babelfishr.ui import workers

    w = rig.window
    monkeypatch.setattr(workers, "run_in_background", lambda *a, **k: None)
    w._refresh_readiness(run_smoke_tests=False)
    assert "Checking" in w.ready_badge.text()
    w._settle_unfinished_readiness("The readiness check was cancelled.")
    assert w.ready_badge.text() == "⚠ Check did not finish"
