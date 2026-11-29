"""Choosing Offline Field Use when the settings cannot be saved.

Found by the Auditor on Preview 17 (0db4745): with a read-only settings
folder the switch reported success with no message, the save error reached
only the log, and the next launch opened in Online / Setup.

Each test uses its own disposable profile (BABELFISHR_HOME on a temporary
folder) and the real window: the mode is chosen through the window's own
menu action, and "after reopening" is a fresh Python process that loads the
same profile and builds the window the way the application does. A write
fails for real - a read-only settings folder (skipped where privileges
ignore folder permissions), or a folder standing where the settings' temporary
file must be written.

- writable: the window shows Offline Field Use at once and after reopening;
- failed save: Offline Field Use is in force in this session (downloads
  refused, the install control off) and the window says, for as long as it
  is unsaved, that it is active now, that saving failed, and to check the
  mode after reopening - which shows the last saved mode; choosing it again
  once the folder is writable saves it and the warning goes;
- a switch waiting for a download reports a failed save the same way.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

from babelfishr.modes import OfflineViolation, OperatingMode

OFFLINE = OperatingMode.FIELD_OFFLINE
ONLINE = OperatingMode.ONLINE_SETUP
TURBO = "large-v3-turbo"
WORDING = ("Offline Field Use is active now - nothing is downloaded in this "
           "session, but saving it failed (")
CHECK = ("BabelFishR may reopen in a different mode: after reopening, check the "
         "operating mode before use. Choose Offline Field Use again to retry saving.")

#: Run in a fresh process: open the profile as the application does and say
#: what the window shows.
PROBE = r"""
import json, sys
from PySide6 import QtWidgets
from babelfishr.app import BabelFishRApp
from babelfishr.config import Config
from babelfishr.ui.main_window import MainWindow

qt_app = QtWidgets.QApplication(sys.argv)
app = BabelFishRApp(config=Config.load())
window = MainWindow(app)
print(json.dumps({"mode": app.mode.value, "button": window.mode_button.text(),
                  "warning": window.warning_banner.text()}))
window.close()
app.close()
"""


@pytest.fixture(scope="module")
def qt_app():
    from PySide6 import QtWidgets

    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """A disposable profile, saved once in Online / Setup with setup done."""
    from babelfishr.config import Config

    home = tmp_path / "profile"
    monkeypatch.setenv("BABELFISHR_HOME", str(home))
    work = tmp_path / "cwd"
    work.mkdir()
    monkeypatch.chdir(work)                 # no settings file in the working folder
    config = Config.load()
    config.mode = ONLINE.value
    config.setup.completed = True
    config.save()
    return config


def reopen(config) -> dict:
    """A fresh process on the same profile: the mode its window shows."""
    env = dict(os.environ, BABELFISHR_HOME=str(config.paths().root),
               QT_QPA_PLATFORM="offscreen")
    done = subprocess.run([sys.executable, "-c", PROBE], env=env, cwd=os.getcwd(),
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def open_window(qt_app, config, monkeypatch):
    from babelfishr.app import BabelFishRApp
    from babelfishr.ui.main_window import MainWindow
    from test_offline_indicator import Jobs

    Jobs(monkeypatch)                       # readiness checks held, not run
    window = MainWindow(BabelFishRApp(config=config))
    window.show()
    qt_app.processEvents()
    return window


def choose(window, mode):
    """The operator's own route: the mode menu's action."""
    window.mode_actions[mode.value].trigger()


def make_unwritable(config, how):
    folder = config.paths().settings.parent
    if how == "read-only folder":
        folder.chmod(0o500)
        if os.access(folder, os.W_OK):
            folder.chmod(0o700)
            pytest.skip("running with privileges that ignore folder permissions")

        def undo():
            folder.chmod(0o700)
    else:
        blocker = config.paths().settings.with_name(config.paths().settings.name + ".tmp")
        blocker.mkdir()

        def undo():
            blocker.rmdir()
    return undo


def offline_is_enforced(window):
    from babelfishr.preparation import install_asr_model, install_language

    assert window.app.mode is OFFLINE
    assert "OFFLINE FIELD USE" in window.mode_button.text()
    assert window.mode_actions[OFFLINE.value].isChecked()
    assert not window.install_model_button.isEnabled()
    with pytest.raises(OfflineViolation):
        install_asr_model(window.app.config, TURBO)
    with pytest.raises(OfflineViolation):
        install_language("es", "en", window.app.mode)


def test_a_saved_switch_shows_offline_now_and_after_reopening(qt_app, profile,
                                                              monkeypatch):
    window = open_window(qt_app, profile, monkeypatch)
    try:
        choose(window, OFFLINE)
        offline_is_enforced(window)
        assert window.app.mode_save_error == ""
        assert "saving it failed" not in window.warning_banner.text()
    finally:
        window.close()
    shown = reopen(profile)
    assert shown["mode"] == OFFLINE.value and "OFFLINE FIELD USE" in shown["button"]
    assert "saving it failed" not in shown["warning"]


@pytest.mark.parametrize("how", ["read-only folder", "blocked temporary file"])
def test_a_failed_save_keeps_offline_and_warns_until_it_is_saved(qt_app, profile,
                                                                 monkeypatch, how):
    window = open_window(qt_app, profile, monkeypatch)
    undo = make_unwritable(profile, how)
    try:
        choose(window, OFFLINE)
        offline_is_enforced(window)            # in force now, saved or not
        assert window.app.mode_save_error
        assert window.warning_banner.isVisible()
        banner = window.warning_banner.text()
        assert WORDING in banner and CHECK in banner, banner
        # Still unsaved: the next launch reads the last saved settings.
        shown = reopen(profile)
        assert shown["mode"] == ONLINE.value and "ONLINE" in shown["button"]
        assert WORDING in window.warning_banner.text()

        undo()
        choose(window, OFFLINE)                 # chosen again: saved now
        offline_is_enforced(window)
        assert window.app.mode_save_error == ""
        assert "saving it failed" not in window.warning_banner.text()
    finally:
        undo_safely(undo)
        window.close()
    shown = reopen(profile)
    assert shown["mode"] == OFFLINE.value and "OFFLINE FIELD USE" in shown["button"]


def undo_safely(undo):
    try:
        undo()
    except OSError:
        pass                                    # already undone


def test_a_switch_waiting_for_a_download_reports_a_failed_save(qt_app, profile,
                                                               monkeypatch):
    import threading
    import types

    import babelfishr.providers.whisper_local as whisper_local
    from babelfishr.download_progress import DownloadCancelled
    from babelfishr.transfers import registry
    from gui_input import pump_until

    started, release = threading.Event(), threading.Event()

    def prepare_model(name, models_root, cancelled=None, **_kw):
        started.set()
        while not release.wait(0.01):
            if cancelled is not None and cancelled():
                raise DownloadCancelled("cancelled")
        raise OSError("stand-in network finished without a model")

    monkeypatch.setattr(whisper_local, "prepare_model", prepare_model)
    if "faster_whisper" not in sys.modules:
        monkeypatch.setitem(sys.modules, "faster_whisper",
                            types.SimpleNamespace(WhisperModel=object))
    window = open_window(qt_app, profile, monkeypatch)
    monkeypatch.setattr(window, "_choose", lambda *a, **k: "Download")
    undo = make_unwritable(profile, "blocked temporary file")
    try:
        window._install_model(TURBO)
        assert started.wait(10) and pump_until(lambda: registry().busy, 10)
        choose(window, OFFLINE)
        assert window.app.mode is ONLINE         # pending: the download is stopping
        assert pump_until(lambda: window.app.mode is OFFLINE, 20)
        assert pump_until(lambda: window._install_worker is None, 20)
        offline_is_enforced(window)
        assert WORDING in window.warning_banner.text()
    finally:
        release.set()
        undo_safely(undo)
        transition = window.app.mode_transition
        if transition is not None:
            transition.abandon("test teardown")
        window.close()
    assert reopen(profile)["mode"] == ONLINE.value
