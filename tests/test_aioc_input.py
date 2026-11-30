"""Receive audio from one AIOC USB adapter, through the normal input path.

The AIOC ("All-In-One-Cable") presents itself to macOS as a USB audio input:
one channel at 48 kHz, a CoreAudio UID, transport USB. These tests drive the
real device listing, LiveAudioSource and InputPanel against a simulated
PortAudio and CoreAudio that behave as they do on a Mac:

* PortAudio reads its device list once, at initialisation, and keeps it
  until it is terminated and initialised again;
* a stream on a USB device that is unplugged can stay "active" while its
  callbacks simply stop, and stopping it can fail;
* a device that comes back is a new CoreAudio object, so PortAudio's old
  entry for it cannot be opened;
* CoreAudio itself is always current.

Receive only: the simulated PortAudio fails the test if anything asks for an
output stream, playback or recording helpers; only the adapter's input is
ever opened, and its serial (push-to-talk) side is never touched.

Before the fix, the same scenarios were reproduced against the baseline
(9b87fe5) with a stdlib-only copy of this simulation: an AIOC plugged in after
launch never appeared, an unplug during capture went unnoticed, a replugged
adapter was never reopened, and times after a reconnection were early by the
length of the outage. Quiet input stayed connected then and must still.

What these are NOT: a test of the physical adapter. Its real name, UID,
rates and behaviour on Eric's Mac are checked with the hardware.
"""

from __future__ import annotations

import datetime as dt
import sys
import threading
import time
import types

import numpy as np
import pytest

from babelfishr.audio import coreaudio, devices
from babelfishr.audio.devices import DeviceIdentity
from babelfishr.audio.source import LiveAudioSource

pytestmark = pytest.mark.unit

AIOC_NAME = "All-In-One-Cable"
AIOC_UID = "AppleUSBAudioEngine:AIOC:All-In-One-Cable:A1B2C3:1"
RATE = 48_000
BLOCK = 480                              # 10 ms


class Phys:
    """One physical device."""

    def __init__(self, name, uid, channels, transport):
        self.name, self.uid, self.channels, self.transport = name, uid, channels, transport
        self.generation = 0
        self.connected = False
        self.stream = None


class FakeStream:
    def __init__(self, world, entry, callback, channels):
        self.world, self.entry, self.callback, self.channels = world, entry, callback, channels
        self.active = False
        self.closed = False
        self.stop_error = None           # raise this from stop()
        self.close_errors = []           # raise these from close(), in turn
        self.start_error = None

    def start(self):
        phys, generation = self.entry
        if self.start_error is not None:
            raise self.start_error
        if not phys.connected or generation != phys.generation:
            raise RuntimeError("Internal PortAudio error [PaErrorCode -9986]")
        self.active = True
        phys.stream = self
        self.world.opened.append((phys.name, generation))
        self.world.streams.append(self)

    def stop(self):
        self.world.calls.append(("stop", self))
        if self.stop_error is not None:
            raise self.stop_error
        self.active = False

    def close(self):
        self.world.calls.append(("close", self))
        if self.close_errors:
            raise self.close_errors.pop(0)
        self.active = False
        self.closed = True
        if self.entry[0].stream is self:
            self.entry[0].stream = None

    def deliver(self, samples):
        phys, generation = self.entry
        if self.active and phys.connected and generation == phys.generation:
            block = np.asarray(samples, dtype=np.float32).reshape(-1, 1)
            self.callback(block, block.shape[0], None, None)
            return True
        return False


class World:
    def __init__(self):
        self.devices = []
        self.opened = []
        self.streams = []
        self.calls = []
        self.initialisations = 0
        self.sd = None

    def plug(self, phys):
        phys.generation += 1
        phys.connected = True
        self.devices.append(phys)
        return phys

    def unplug(self, phys):
        phys.connected = False
        self.devices.remove(phys)


def fake_portaudio(world):
    module = types.ModuleType("sounddevice")
    state = {"snapshot": []}

    def _initialize():
        world.initialisations += 1
        state["snapshot"] = [(p, p.generation) for p in world.devices]

    def _terminate():
        state["snapshot"] = []

    def query_devices():
        return [{"name": p.name, "max_input_channels": p.channels,
                 "default_samplerate": float(RATE), "hostapi": 0}
                for p, _g in state["snapshot"]]

    def InputStream(device, channels, samplerate, blocksize, dtype, callback):
        assert channels == 1, "the AIOC has one input channel"
        return FakeStream(world, state["snapshot"][device], callback, channels)

    def receive_only(*_args, **_kwargs):
        pytest.fail("something asked for audio output: BabelFishR is receive-only")

    module._initialize = _initialize
    module._terminate = _terminate
    module.query_devices = query_devices
    module.query_hostapis = lambda: [{"name": "Core Audio"}]
    module.default = types.SimpleNamespace(device=(-1, -1))
    module.get_portaudio_version = lambda: (1, "PortAudio V19 (simulated)")
    module.InputStream = InputStream
    for name in ("OutputStream", "Stream", "RawOutputStream", "RawStream",
                 "play", "playrec", "rec"):
        setattr(module, name, receive_only)
    _initialize()                        # as importing sounddevice does
    return module


@pytest.fixture
def world(monkeypatch):
    made = World()
    sd = fake_portaudio(made)
    made.sd = sd
    monkeypatch.setitem(sys.modules, "sounddevice", sd)
    monkeypatch.setattr(devices, "_sounddevice", lambda: sd)
    monkeypatch.setattr(coreaudio, "list_input_devices", lambda: [
        coreaudio.CoreAudioDevice(p.uid, p.name, p.channels, p.transport)
        for p in made.devices])
    monkeypatch.setattr(coreaudio, "present_input_uids",
                        lambda timeout=None: frozenset(p.uid for p in made.devices if p.uid))
    monkeypatch.setattr(devices, "_backend_inputs", None)
    monkeypatch.setattr(devices, "_open_streams", 0)
    return made


def mic():
    return Phys("MacBook Pro Microphone", "BuiltInMicrophoneDevice", 1, "builtin")


def aioc(uid=AIOC_UID):
    return Phys(AIOC_NAME, uid, 1, "usb")


def listed(name=AIOC_NAME):
    return [d for d in devices.list_input_devices() if d.name == name]


def wait_for(predicate, seconds=3.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class Feeder:
    """The device's callbacks: a block every 10 ms while it is connected."""

    def __init__(self, phys, samples=None):
        self.phys = phys
        self.samples = samples if samples is not None else np.zeros(BLOCK)
        self.stop_event = threading.Event()
        self.delivered = 0
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        position = 0
        while not self.stop_event.is_set():
            stream = self.phys.stream
            if stream is not None:
                chunk = np.take(self.samples, range(position, position + BLOCK), mode="wrap")
                if stream.deliver(chunk):
                    self.delivered += 1
                    position += BLOCK
            time.sleep(BLOCK / RATE)

    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=2.0)


def capture(identity, events):
    source = LiveAudioSource(identity=identity, sample_rate=RATE, block_size=BLOCK,
                             reconnect=True,
                             on_status=lambda kind, message: events.append((kind, message)))
    source.watch_interval = 0.05
    source.stall_seconds = 0.3
    return source


def kinds(events):
    return [kind for kind, _message in events]


# ---- discovery and selection -------------------------------------------------

def test_an_aioc_plugged_in_after_launch_is_listed(world):
    world.plug(mic())
    assert listed() == []                               # the window opens
    world.plug(aioc())                                  # plugged in afterwards
    found = listed()                                    # Rescan / the next listing
    assert len(found) == 1
    adapter = found[0]
    assert adapter.uid == AIOC_UID and adapter.transport == "usb"
    assert adapter.max_input_channels == 1 and not adapter.is_builtin
    assert DeviceIdentity.parse(adapter.identity.token()).uid == AIOC_UID


def test_an_aioc_unplugged_while_idle_is_missing_and_nothing_replaces_it(world):
    world.plug(mic())
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    world.unplug(adapter)
    resolution = devices.resolve_input(identity)
    assert resolution.missing, resolution
    assert [d.name for d in devices.list_input_devices()] == ["MacBook Pro Microphone"]


def test_two_identical_aiocs_with_no_uid_are_refused_not_guessed(world):
    world.plug(aioc(uid=""))
    world.plug(aioc(uid=""))
    found = listed()
    assert len(found) == 2
    resolution = devices.resolve_input(found[0].identity)
    assert resolution.ambiguous and len(resolution.candidates) == 2


# ---- level and capture ---------------------------------------------------------

def test_level_and_capture_from_the_aioc(world):
    from babelfishr.audio.meter import LevelMeter
    from babelfishr.testing import tone

    adapter = world.plug(aioc())
    identity = listed()[0].identity
    signal = tone(1.0, 1000.0, RATE, level_dbfs=-17.0)   # -20 dBFS RMS
    feeder = Feeder(adapter, signal.astype(np.float32))
    events = []
    source = capture(identity, events)
    source.start()
    try:
        meter = LevelMeter()
        blocks = []
        while len(blocks) < 40:
            block = source.read(timeout=2.0)
            assert block is not None, "no audio from the adapter"
            blocks.append(block)
        reading = meter.update(blocks[-1])
    finally:
        feeder.stop()
        source.stop()
    assert reading.rms_dbfs == pytest.approx(-20.0, abs=0.5)
    captured = np.concatenate([b.samples for b in blocks])
    assert captured.size == 40 * BLOCK
    assert np.allclose(captured, signal[:captured.size], atol=1e-6)
    assert [b.start_frame for b in blocks] == [i * BLOCK for i in range(40)]
    assert world.opened == [(AIOC_NAME, 1)]
    assert "disconnected" not in kinds(events)


def test_quiet_input_stays_connected_while_callbacks_continue(world):
    """Squelch closed: digital silence, but the device keeps calling back."""
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    feeder = Feeder(adapter, np.zeros(BLOCK, dtype=np.float32))
    events = []
    source = capture(identity, events)
    source.start()
    try:
        time.sleep(1.2)                                  # four stall limits
        delivered = feeder.delivered
    finally:
        feeder.stop()
        source.stop()
    assert delivered > 50
    assert kinds(events) == ["connected", "stopped"], events


# ---- loss, recovery and true time -----------------------------------------------

def test_an_unplug_during_capture_is_reported_and_nothing_else_is_opened(world):
    builtin = world.plug(mic())
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    feeder = Feeder(adapter)
    events = []
    source = capture(identity, events)
    source.start()
    try:
        assert wait_for(lambda: feeder.delivered > 5)
        world.unplug(adapter)            # callbacks stop; the stream still says active
        assert adapter.stream is None or adapter.stream.active
        assert wait_for(lambda: "disconnected" in kinds(events), 2.0), events
        assert wait_for(lambda: "reconnect-failed" in kinds(events), 2.0), events
    finally:
        feeder.stop()
        source.stop()
    assert all(name == AIOC_NAME for name, _g in world.opened), world.opened
    assert builtin.stream is None, "the built-in microphone was opened in its place"
    assert kinds(events).count("disconnected") == 1, "one disconnection, reported once"


def test_a_device_that_stops_calling_back_is_lost_even_while_listed(world):
    """A wedged driver: CoreAudio still lists the adapter, but no audio comes."""
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    feeder = Feeder(adapter)
    events = []
    source = capture(identity, events)
    source.start()
    try:
        assert wait_for(lambda: feeder.delivered > 5)
        feeder.stop()                                    # callbacks stop, device listed
        assert wait_for(lambda: "disconnected" in kinds(events), 2.0), events
        message = dict(events)["disconnected"]
        assert "no audio callbacks" in message
    finally:
        feeder.stop()
        source.stop()


def test_a_replugged_aioc_is_reopened_and_stamped_with_true_time(world):
    world.plug(mic())
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    feeder = Feeder(adapter)
    events = []
    source = capture(identity, events)
    source.start()
    try:
        assert wait_for(lambda: feeder.delivered > 5)
        world.unplug(adapter)
        assert wait_for(lambda: "disconnected" in kinds(events), 2.0)
        time.sleep(1.0)                                   # away for a second
        world.plug(adapter)                               # a new CoreAudio object
        assert wait_for(lambda: "reconnected" in kinds(events), 5.0), events
        # Only blocks from the new stream from here on.
        while source._queue.qsize():
            source._queue.get_nowait()
        block = source.read(timeout=2.0)
        arrived = dt.datetime.now(dt.timezone.utc)
    finally:
        feeder.stop()
        source.stop()
    assert block is not None
    assert abs((arrived - block.timestamp).total_seconds()) < 0.3, \
        "times after a reconnection must not run early by the outage"
    assert world.opened == [(AIOC_NAME, 1), (AIOC_NAME, 2)]
    logged = [kind for _when, kind, _m in source.connection_log]
    assert logged[:3] == ["connected", "disconnected", "reconnect-failed"]
    assert "reconnected" in logged


# ---- the backend is never re-read under a live handle -----------------------------

def test_the_device_list_is_not_reread_while_a_stream_is_open(world):
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    feeder = Feeder(adapter)
    source = capture(identity, [])
    source.watch_interval = 30.0                          # no reconnection here
    source.start()
    try:
        before = world.initialisations
        world.plug(Phys("USB Audio CODEC", "AppleUSBAudioEngine:CODEC:1", 2, "usb"))
        assert listed("USB Audio CODEC") == [], "listed without re-reading PortAudio"
        assert world.initialisations == before, "PortAudio re-initialised under an open stream"
        assert devices.open_streams() == 1
    finally:
        feeder.stop()
        source.stop()
    assert devices.open_streams() == 0
    assert listed("USB Audio CODEC"), "re-read once the stream closed"


def test_stop_failing_at_unplug_still_closes_and_releases_the_stream(world):
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    source = capture(identity, [])
    source.watch_interval = 30.0
    source.start()
    stream = adapter.stream
    stream.stop_error = RuntimeError("Error stopping stream: device removed")
    source._close_stream()
    assert ("close", stream) in world.calls, "close was skipped because stop raised"
    assert stream.closed
    assert devices.open_streams() == 0
    assert devices.refresh_backend(force=True), "a released handle must not block re-reading"
    source.stop()


def test_a_stream_that_will_not_close_keeps_the_guard_until_it_does(world):
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    source = capture(identity, [])
    source.watch_interval = 30.0
    source.start()
    stream = adapter.stream
    stream.stop_error = RuntimeError("device removed")
    stream.close_errors = [RuntimeError("Error closing stream")]
    source._close_stream()
    assert not stream.closed
    assert devices.open_streams() == 1, "a live handle stopped counting as open"
    before = world.initialisations
    assert not devices.refresh_backend(force=True)
    assert world.initialisations == before, "PortAudio re-initialised under a live handle"
    source._retry_unreleased()                            # close succeeds this time
    assert stream.closed and devices.open_streams() == 0
    assert devices.refresh_backend(force=True)
    source.stop()


def test_a_stream_that_fails_to_start_is_closed_and_not_left_counted(world):
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    source = capture(identity, [])
    original = world.sd.InputStream

    def failing(**kwargs):
        stream = original(**kwargs)
        stream.start_error = RuntimeError("Error starting stream")
        return stream

    world.sd.InputStream = failing
    with pytest.raises(RuntimeError, match="starting"):
        source.start()
    assert [kind for kind, s in world.calls if kind == "close"], "the failed stream was not closed"
    assert devices.open_streams() == 0
    assert adapter.stream is None


def test_stop_failing_during_an_unplug_still_recovers_on_replug(world):
    adapter = world.plug(aioc())
    identity = listed()[0].identity
    feeder = Feeder(adapter)
    events = []
    source = capture(identity, events)
    source.start()
    try:
        assert wait_for(lambda: feeder.delivered > 5)
        adapter.stream.stop_error = RuntimeError("device removed")
        world.unplug(adapter)
        assert wait_for(lambda: "disconnected" in kinds(events), 2.0)
        world.plug(adapter)
        assert wait_for(lambda: "reconnected" in kinds(events), 5.0), events
        assert devices.open_streams() == 1
    finally:
        feeder.stop()
        source.stop()
    assert devices.open_streams() == 0


# ---- the input panel, between watches --------------------------------------------

@pytest.fixture
def panel_app(tmp_path):
    from babelfishr.app import BabelFishRApp
    from babelfishr.config import Config

    config = Config()
    config.database = str(tmp_path / "test.sqlite3")
    config.recording.directory = str(tmp_path / "recordings")
    config.asr.engine = "mock"
    config.translate.engine = "mock"
    config.source_path = str(tmp_path / "settings.toml")
    application = BabelFishRApp(config=config)
    yield application
    application.close()


def test_the_input_panel_follows_the_aioc_between_watches(world, panel_app, monkeypatch):
    widgets = pytest.importorskip("PySide6.QtWidgets")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets.QApplication.instance() or widgets.QApplication([])
    from babelfishr.ui import input_panel as panel_module

    world.plug(mic())
    panel = panel_module.InputPanel(panel_app)
    try:
        assert panel.poll_inputs() is False                # the first look sets the baseline
        texts = [panel.device_box.itemText(i) for i in range(panel.device_box.count())]
        assert not any(AIOC_NAME in t for t in texts)

        adapter = world.plug(aioc())                       # plugged in: listed, no Rescan
        assert panel.poll_inputs() is True
        texts = [panel.device_box.itemText(i) for i in range(panel.device_box.count())]
        row = [t for t in texts if AIOC_NAME in t]
        assert row and "usb input" in row[0]
        device = listed()[0]
        panel_app.config.record_input_selection(device, save=False)
        panel.refresh_devices()
        assert "CONNECTED" in panel.status_label.text()
        assert "NOT CONNECTED" not in panel.status_label.text()

        world.unplug(adapter)                              # unplugged: it says so
        assert panel.poll_inputs() is True
        assert "NOT CONNECTED" in panel.status_label.text()
        assert panel.device_box.currentIndex() == 0, "something else was selected"

        world.plug(adapter)                                # back: selected again
        assert panel.poll_inputs() is True
        assert AIOC_NAME in panel.device_box.currentText()
        assert "NOT CONNECTED" not in panel.status_label.text()

        panel.set_monitoring(True)                         # never during a watch
        world.unplug(adapter)
        assert panel.poll_inputs() is False
    finally:
        panel.set_monitoring(False)
        panel.close()


def test_the_panel_stops_polling_where_coreaudio_cannot_say(world, panel_app, monkeypatch):
    widgets = pytest.importorskip("PySide6.QtWidgets")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets.QApplication.instance() or widgets.QApplication([])
    from babelfishr.ui import input_panel as panel_module

    monkeypatch.setattr(coreaudio, "present_input_uids", lambda timeout=None: None)
    panel = panel_module.InputPanel(panel_app)
    try:
        panel._hotplug_timer.start()
        assert panel.poll_inputs() is False
        assert not panel._hotplug_timer.isActive()
    finally:
        panel.close()
