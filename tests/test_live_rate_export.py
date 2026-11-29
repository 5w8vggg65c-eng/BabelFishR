"""Live-rate capture, alone and while a throttled export runs (synthetic).

The same synthetic input - low noise with three speech-like bursts from
babelfishr.testing - is delivered through the real LiveAudioSource callback at
the rate a real input would deliver it (one block per block duration, against
absolute deadlines), and goes through the real capture, recorder, store and
pipeline. Only the physical stream is stubbed, and transcription is the mock
engine with a fixed synthetic cost. It runs twice: alone, and while a bundle
export of an earlier Session copies its recordings in small, deliberately slow
chunks on a thread of its own, from a frozen read-only snapshot as the window's
export does.

Measured in each run, and written with the environment that produced them to
``live-rate-measurements.json`` in ``$BABELFISHR_REPORT_DIR`` when that is set
(the macOS preview uploads that folder), otherwise in the test's own folder:

- Stop: how long stop_session() takes to return, and until the stream is closed;
- meter: from the block that starts each burst being delivered to the first
  level reading that shows it;
- lost frames: dropped by the source's queue, and capture gaps recorded;
- processing-queue delay: from each recording being announced to its
  transcription starting;
- time to first text: from the first burst's last block being delivered to
  its transcript;
- WAV continuity: each saved WAV equals the input exactly at one offset, in
  order and without overlap.

Behaviour is asserted: no lost frames, sample-exact WAVs, each WAV flushed to
disk before inference, the export still copying when the input ended, an
owner-only (0700) staging folder during the copy, and exported files identical
to their sources by SHA-256. Latencies are recorded, bounded only widely enough
to catch a hang: a shared runner's timing is not a performance claim.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import platform
import shutil
import sys
import threading
import time
import types
import wave

import numpy as np
import pytest

from babelfishr.app import BabelFishRApp
from babelfishr.audio.devices import AudioDevice
from babelfishr.audio.source import LiveAudioSource
from babelfishr.audio.wavefile import _encode
from babelfishr.providers.mock import MockTranscriptionEngine, MockTranslationEngine
from babelfishr.storage import Store
from babelfishr.testing import build_fixture

SR = 48_000
BLOCK = 2048                 # the configured default block size
ENGINE_COST = 0.25           # synthetic inference time per recording, seconds
VOICE = {"kind": "voice", "level_dbfs": -14}
SPEC = [{"gap": 0.6}, dict(VOICE, duration=1.2), {"gap": 1.6},
        dict(VOICE, duration=1.2), {"gap": 1.6}, dict(VOICE, duration=1.0), {"gap": 1.8}]
CHUNK = 16 * 1024            # the throttled export copies this much at a time...
PAUSE = 0.2                  # ...then waits this long, until released


def environment() -> dict:
    return {
        "produced_by": "tests/test_live_rate_export.py, from the source tree "
                       "(not the packaged app)",
        "platform": platform.platform(), "machine": platform.machine(),
        "python": platform.python_version(), "cpu_count": os.cpu_count(),
        "ci_runner": os.environ.get("RUNNER_NAME", ""),
        "ci_image": os.environ.get("ImageOS", ""),
        "github_run": "/".join(filter(None, (os.environ.get("GITHUB_RUN_ID", ""),
                                             os.environ.get("GITHUB_RUN_ATTEMPT", "")))),
        "commit": os.environ.get("GITHUB_SHA", ""),
        "block_frames": BLOCK, "sample_rate": SR, "engine_cost_s": ENGINE_COST,
    }


class _FakeStream:
    active = True

    def __init__(self):
        self.closed = threading.Event()

    def stop(self):
        pass

    def close(self):
        self.closed.set()


def live_source(monkeypatch):
    """The real LiveAudioSource with its production queue; only the
    physical stream and the device lookup are stubbed."""
    monkeypatch.setitem(sys.modules, "sounddevice", types.ModuleType("sounddevice"))
    source = LiveAudioSource(device=None, sample_rate=SR, block_size=BLOCK,
                             reconnect=False)
    device = AudioDevice(index=0, name="synthetic input", max_input_channels=1,
                         default_sample_rate=SR)
    monkeypatch.setattr(source, "_resolve_device", lambda: device)
    stream = _FakeStream()
    monkeypatch.setattr(source, "_open_stream", lambda: setattr(source, "_stream", stream))
    return source, stream


def synthetic_input():
    fixture = build_fixture(SPEC, sample_rate=SR, seed=7)
    audio = fixture.audio[:fixture.audio.size // BLOCK * BLOCK]
    audio = audio.astype(np.float32)        # what a callback delivers
    bursts = [(int(round(t.start * SR)), int(round((t.start + t.duration) * SR)))
              for t in fixture.transmissions]
    return audio, bursts


def as_int16(samples) -> np.ndarray:
    raw, _ = _encode(np.asarray(samples, dtype=np.float64), 16)
    return np.frombuffer(raw, dtype="<i2")


def wav_int16(path) -> np.ndarray:
    with wave.open(str(path), "rb") as handle:
        assert (handle.getnchannels(), handle.getsampwidth(), handle.getframerate()) \
            == (1, 2, SR)
        return np.frombuffer(handle.readframes(handle.getnframes()), dtype="<i2")


def sha256(path) -> str:
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


class ThrottledCopy:
    """The export's recording copy (export._copy_recording): real chunked
    reads and writes, the cancel check before each, and a pause between
    chunks until released. Records the staging folder's mode while a copy
    is under way."""

    def __init__(self):
        self.release = threading.Event()
        self.started = threading.Event()
        self.staging_modes = set()
        self.copied = 0

    def __call__(self, source, target, check, keep_mode=True):
        target = pathlib.Path(target)
        staging = target.parents[2]          # <staging>/bundle/audio/<name>
        with open(source, "rb") as src, open(target, "wb") as dst:
            while True:
                check()
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                dst.write(chunk)
                self.copied += len(chunk)
                self.staging_modes.add(staging.stat().st_mode & 0o777)
                self.started.set()
                self.release.wait(PAUSE)
        if keep_mode:
            shutil.copystat(source, target)


def earlier_session(config, store):
    """An earlier Session with recordings, for the export to copy."""
    from babelfishr.testing import standard_fixture

    wav = standard_fixture(SR).write(str(pathlib.Path(config.app_home) / "earlier.wav"))
    app = BabelFishRApp(config=config, store=store)
    app.transcription, app.translation = MockTranscriptionEngine(), MockTranslationEngine()
    session = app.start_session(replay_path=wav, name="earlier")
    app.run_replay()
    app.wait_for_processing(timeout=60)
    app.stop_session()
    rows = store.list_transmissions(session_id=session.id)
    assert rows and all(t.audio_path for t in rows)
    return session


def live_run(monkeypatch, config, store, export=None):
    audio, bursts = synthetic_input()
    reference = as_int16(audio)
    source, stream = live_source(monkeypatch)
    log = {"announced": [], "transcribed": [], "first_text": None, "levels": []}
    synced, attempted = set(), set()
    real_fsync = os.fsync

    def fsync(fd):
        info = os.fstat(fd)
        attempted.add((info.st_dev, info.st_ino))
        real_fsync(fd)
        synced.add((info.st_dev, info.st_ino))

    monkeypatch.setattr(os, "fsync", fsync)

    def flushed(path) -> bool:
        # Data flushed; the folder entry as far as the volume allows.
        info, folder = os.stat(path), os.stat(os.path.dirname(path))
        return (info.st_dev, info.st_ino) in synced \
            and (folder.st_dev, folder.st_ino) in attempted

    class Engine(MockTranscriptionEngine):
        def transcribe(self, samples, sample_rate, **kwargs):
            log["transcribed"].append((time.monotonic(), [
                tx.audio_path for _, tx in log["announced"] if not flushed(tx.audio_path)]))
            time.sleep(ENGINE_COST)
            return super().transcribe(samples, sample_rate, **kwargs)

    def on_event(event):
        now = time.monotonic()
        if event.kind == "transmission":
            log["announced"].append((now, event.payload))
        elif event.kind == "level":
            log["levels"].append((now, event.payload.peak_dbfs))
        elif event.kind == "updated" and log["first_text"] is None \
                and getattr(event.payload, "transcript", ""):
            log["first_text"] = now

    app = BabelFishRApp(config=config, store=store)
    app.transcription, app.translation = Engine(), MockTranslationEngine()
    app.events.subscribe(on_event)
    session = app.start_session(source=source, name="live rate", target_language="fr")
    app.begin_capture()

    blocks = audio.reshape(-1, BLOCK)
    delivered = np.zeros(len(blocks))
    lateness = np.zeros(len(blocks))
    t0 = time.monotonic() + 0.05
    for index, block in enumerate(blocks):
        deadline = t0 + (index + 1) * BLOCK / SR     # the block has been "heard"
        wait = deadline - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        delivered[index] = time.monotonic()
        lateness[index] = delivered[index] - deadline
        source._callback(block.reshape(-1, 1), BLOCK, None, None)
    export_running = export is not None and export["thread"].is_alive()

    stop_called = time.monotonic()
    app.stop_session()
    stop_returned = time.monotonic()
    assert stream.closed.wait(10), "the input stream was not closed after Stop"
    stream_closed = time.monotonic()
    deadline = time.monotonic() + 60
    while app.outstanding_work() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert app.outstanding_work() == 0
    app.wait_for_session_ends(10.0)

    # --- WAV continuity: each recording is the input at one offset --------
    rows = sorted(store.list_transmissions(session_id=session.id),
                  key=lambda t: t.started_at)
    offsets = []
    for tx in rows:
        saved = wav_int16(tx.audio_path)
        probe = saved[:256]
        hits = [i for i in np.flatnonzero(reference == probe[0])
                if np.array_equal(reference[i:i + probe.size], probe)]
        assert len(hits) == 1, f"{tx.audio_path}: placed {len(hits)} times in the input"
        start = int(hits[0])
        assert np.array_equal(reference[start:start + saved.size], saved), \
            f"{tx.audio_path} differs from the input it recorded"
        offsets.append((start, start + saved.size))
    assert len(rows) == len(bursts), (len(rows), len(bursts))
    assert all(a[1] <= b[0] for a, b in zip(offsets, offsets[1:])), offsets
    for (begin, end), (first, last) in zip(bursts, offsets):
        assert first <= begin and end <= last, "a burst was not recorded whole"

    # --- figures ------------------------------------------------------------
    def block_of(sample):
        return min(len(blocks) - 1, sample // BLOCK)

    meter = []
    for begin, _end in bursts:
        onset = delivered[block_of(begin)]
        shown = [t for t, peak in log["levels"] if t >= onset and peak > -30.0]
        meter.append(round(shown[0] - onset, 4) if shown else None)
    starts = [t for t, _ in log["transcribed"]]
    announced = [t for t, _ in log["announced"]]
    queue = [round(s - a, 4) for a, s in zip(announced, starts)]
    first_burst_end = delivered[block_of(bursts[0][1] - 1)]
    gaps = store.capture_gaps(session.id)
    figures = {
        "transmissions": len(rows),
        "audio_seconds": round(audio.size / SR, 3),
        "feeder_max_late_s": round(float(lateness.max()), 4),
        "stop_return_s": round(stop_returned - stop_called, 4),
        "stop_to_stream_closed_s": round(stream_closed - stop_called, 4),
        "meter_latency_s": meter,
        "lost_frames": {"source_dropped": int(source.dropped_frames),
                        "capture_dropped": int(app.capture.dropped_frames
                                               if app.capture else 0),
                        "recorded_gaps": int(sum(g.frames for g in gaps))},
        "queue_delay_s": queue,
        "time_to_first_text_s": (round(log["first_text"] - first_burst_end, 4)
                                 if log["first_text"] else None),
        "wav_continuity": "sample-exact, in order, no overlap",
        "wav_flushed_before_inference": True,      # asserted below
        "wav_folder_fsync_succeeded": sum(
            (os.stat(os.path.dirname(t.audio_path)).st_dev,
             os.stat(os.path.dirname(t.audio_path)).st_ino) in synced for t in rows),
        "wav_sha256": [sha256(tx.audio_path) for tx in rows],
        "export_running_when_input_ended": export_running,
    }
    # Behaviour.
    assert source.dropped_frames == 0 and not gaps, figures["lost_frames"]
    assert log["transcribed"] and all(not missing for _, missing in log["transcribed"]), \
        f"given to inference before being flushed to disk: {log['transcribed']}"
    assert log["first_text"] is not None, "no transcript appeared"
    assert all(m is not None for m in meter), "the meter never showed a burst"
    # Hang guards only.
    assert figures["stop_return_s"] < 5 and figures["stop_to_stream_closed_s"] < 10
    assert max(meter) < 5 and figures["time_to_first_text_s"] < 30
    return figures


def test_live_rate_capture_with_and_without_a_throttled_export(
        monkeypatch, config, store, tmp_path):
    import babelfishr.export as export_module

    config.app_home = str(tmp_path / "home")
    pathlib.Path(config.app_home).mkdir(parents=True)
    earlier = earlier_session(config, store)
    results = {"environment": environment(), "runs": {}}

    results["runs"]["alone"] = live_run(monkeypatch, config, store)

    copy = ThrottledCopy()
    monkeypatch.setattr(export_module, "_copy_recording", copy)
    destination = tmp_path / "exports" / "earlier bundle"
    outcome = {}

    def run_export():
        snapshot = Store.open_snapshot(store.path, recordings_dir=str(store.recordings_dir))
        try:
            outcome["path"] = export_module.export_session(snapshot, earlier.id,
                                                           str(destination))
        except BaseException as exc:  # noqa: BLE001 - reported below
            outcome["error"] = exc
        finally:
            snapshot.close()

    export = {"thread": threading.Thread(target=run_export, daemon=True)}
    export["thread"].start()
    assert copy.started.wait(10), "the export never started copying"
    try:
        results["runs"]["with throttled export"] = live_run(monkeypatch, config, store,
                                                            export=export)
    finally:
        copy.release.set()
        export["thread"].join(60)
    assert not export["thread"].is_alive() and "error" not in outcome, outcome
    assert results["runs"]["with throttled export"]["export_running_when_input_ended"], \
        "the export finished before the input did; nothing was measured under it"
    assert copy.staging_modes == {0o700}, copy.staging_modes

    # The export: every recording, byte-identical by SHA-256.
    bundle = pathlib.Path(outcome["path"])
    manifest = json.loads((bundle / "session.json").read_text(encoding="utf-8"))
    sources = {t.id: t.audio_path for t in store.list_transmissions(session_id=earlier.id)}
    assert set(manifest["audio_files"]) == set(sources)
    hashes = {}
    for tx_id, relative in manifest["audio_files"].items():
        exported, original = sha256(bundle / relative), sha256(sources[tx_id])
        assert exported == original, f"{relative} differs from its recording"
        hashes[relative] = exported
    assert not list(destination.parent.glob(".babelfishr-export-*")), "staging left behind"
    results["export"] = {"files": len(hashes), "bytes_copied_throttled": copy.copied,
                         "sha256": hashes, "staging_modes": sorted(oct(m) for m in
                                                                   copy.staging_modes)}

    report = pathlib.Path(os.environ.get("BABELFISHR_REPORT_DIR") or tmp_path)
    report.mkdir(parents=True, exist_ok=True)
    (report / "live-rate-measurements.json").write_text(
        json.dumps(results, indent=2), encoding="utf-8")
    print(json.dumps(results, indent=2))
