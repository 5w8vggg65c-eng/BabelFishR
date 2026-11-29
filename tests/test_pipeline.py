"""Pipeline behaviour: threading isolation, state machine, ordering, recovery."""

from __future__ import annotations

import pathlib
import time

import numpy as np
import pytest

from babelfishr.app import BabelFishRApp
from babelfishr.models import ContentClass, ProcessingState
from babelfishr.pipeline import EventBus, PipelineState, Recorder
from babelfishr.providers.mock import MockTranscriptionEngine, MockTranslationEngine


def test_event_bus_delivers_to_subscribers_and_queue():
    bus = EventBus()
    seen = []
    bus.subscribe(seen.append)
    bus.publish("state", "listening")
    assert [e.payload for e in seen] == ["listening"]
    assert [e.payload for e in bus.drain()] == ["listening"]


def test_event_bus_survives_a_broken_subscriber():
    bus = EventBus()
    bus.subscribe(lambda event: 1 / 0)
    good = []
    bus.subscribe(good.append)
    bus.publish("state", "x")  # must not raise
    assert good


def test_recorder_path_layout(tmp_path):
    from babelfishr.models import Session, Transmission

    recorder = Recorder(str(tmp_path), layout="{date}/{session}")
    session = Session(id="sess_1", profile_label="GMRS 16")
    tx = Transmission(id="tx_1", session_id="sess_1")
    path = recorder.path_for(tx, session)
    assert "sess_1" in str(path)
    assert path.suffix == ".wav"
    assert tx.started_at.strftime("%Y-%m-%d") in str(path)


def test_recorder_falls_back_on_a_bad_layout(tmp_path):
    from babelfishr.models import Session, Transmission

    recorder = Recorder(str(tmp_path), layout="{nonsense}")
    path = recorder.path_for(Transmission(), Session(id="s"))
    assert path.name.endswith(".wav")


def test_states_progress_through_the_expected_sequence(app, fixture_wav):
    states = []
    app.events.subscribe(
        lambda event: states.append(event.payload) if event.kind == "state" else None)
    app.select_engines()
    app.start_session(replay_path=fixture_wav, name="states")
    app.run_replay()
    assert PipelineState.LISTENING in states
    assert PipelineState.RECEIVING in states
    assert PipelineState.TRANSCRIBING in states


def test_transmission_is_stored_before_processing(app, fixture_wav):
    """Audio must be durable before any engine is allowed to fail."""
    captured = []
    app.events.subscribe(
        lambda event: captured.append(event.payload)
        if event.kind == "transmission" else None)
    app.select_engines()
    app.start_session(replay_path=fixture_wav, name="durable")
    app.run_replay()
    assert captured
    for tx in captured:
        assert tx.audio_path and pathlib.Path(tx.audio_path).exists()


def test_the_original_wav_is_flushed_to_disk_before_inference(config, store, fixture_wav,
                                                               monkeypatch):
    """Every recording's data and its folder entry have been fsync'd by the
    time the transcription engine is called - for the recording it is given
    and every other one captured so far - so inference never runs on audio
    that exists only in a cache."""
    import os

    synced, attempted = set(), set()
    real_fsync = os.fsync

    def fsync(fd):
        info = os.fstat(fd)
        attempted.add((info.st_dev, info.st_ino))
        real_fsync(fd)
        synced.add((info.st_dev, info.st_ino))

    monkeypatch.setattr(os, "fsync", fsync)
    captured, checked = [], []

    def on_disk(path):
        # The file's data flushed; its folder entry flushed as far as the
        # volume allows (some refuse an fsync on a directory).
        info = os.stat(path)
        folder = os.stat(os.path.dirname(path))
        return ((info.st_dev, info.st_ino) in synced
                and (folder.st_dev, folder.st_ino) in attempted)

    class Recording(MockTranscriptionEngine):
        def transcribe(self, audio, sample_rate, **kwargs):
            # Recorded, not asserted here: the pipeline would catch it as an
            # engine failure.
            checked.append((len(captured), [tx.audio_path for tx in captured
                                            if not on_disk(tx.audio_path)]))
            return super().transcribe(audio, sample_rate, **kwargs)

    app = BabelFishRApp(config=config, store=store)
    app.events.subscribe(lambda event: captured.append(event.payload)
                         if event.kind == "transmission" else None)
    app.transcription = Recording()
    app.translation = MockTranslationEngine()
    app.start_session(replay_path=fixture_wav, name="durable")
    app.run_replay()
    app.stop_session()
    assert len(captured) >= 2 and checked, "no inference ran"
    assert all(count >= 1 for count, _ in checked), "inference before any recording"
    assert all(not missing for _, missing in checked), \
        f"given to inference before being flushed to disk: {checked}"


def test_same_language_skips_translation(config, store, fixture_wav):
    app = BabelFishRApp(config=config, store=store)
    app.transcription = MockTranscriptionEngine()
    app.translation = MockTranslationEngine()
    app.start_session(replay_path=fixture_wav, target_language="en", name="same")
    app.run_replay()
    english = [t for t in app.transmissions() if t.source_language == "en"]
    assert english
    for tx in english:
        assert tx.translation == ""
        assert tx.state is ProcessingState.COMPLETE
    app.stop_session()


def test_specified_source_language_is_honoured(config, store, fixture_wav):
    app = BabelFishRApp(config=config, store=store)
    app.transcription = MockTranscriptionEngine()
    app.translation = MockTranslationEngine()
    app.start_session(replay_path=fixture_wav, source_language="pt",
                      source_language_mode="specified", name="forced")
    app.run_replay()
    assert all(t.source_language == "pt" for t in app.transmissions() if t.transcript)
    app.stop_session()


def test_static_reaches_the_transcription_engine(config, store, tmp_path):
    """Static is transcribed, and no setting can prevent it.

    The original version of this test asserted the opposite, and a real Mac
    showed why that was wrong: the classifier is a heuristic, and a
    transmission it mislabels is one the operator never gets to read. There
    is no longer an auto_process_noise knob to turn off, so the test drives
    the only remaining lever - the config - and proves it changes nothing.
    """
    from babelfishr.testing import build_fixture

    fixture = build_fixture(
        [{"gap": 1.0}, {"kind": "static", "duration": 3.0, "level_dbfs": -20},
         {"gap": 1.0}], sample_rate=48_000)
    path = fixture.write(str(tmp_path / "static.wav"))

    app = BabelFishRApp(config=config, store=store)
    engine = MockTranscriptionEngine()
    app.transcription = engine
    app.translation = MockTranslationEngine()
    app.start_session(replay_path=path, name="noise")
    app.run_replay()

    noise = [t for t in app.transmissions()
             if t.content_class is ContentClass.NOISE]
    assert noise, "the static burst was not captured"
    assert all(t.state is not ProcessingState.SKIPPED for t in noise)
    assert engine.calls >= len(noise)
    app.stop_session()


def test_engine_metadata_is_recorded(app, fixture_wav):
    app.select_engines()
    app.start_session(replay_path=fixture_wav, name="provenance")
    app.run_replay()
    for tx in app.transmissions():
        if tx.transcript:
            assert tx.transcription_engine
            assert tx.transcription_engine_version


def test_capture_does_not_block_on_slow_transcription(config, store, fixture_wav,
                                                      expected_transmissions):
    """A slow engine must delay transcripts, never the capture thread."""

    class SlowEngine(MockTranscriptionEngine):
        def transcribe(self, audio, sample_rate, **kwargs):
            time.sleep(0.25)
            return super().transcribe(audio, sample_rate, **kwargs)

    app = BabelFishRApp(config=config, store=store)
    app.transcription = SlowEngine()
    app.translation = MockTranslationEngine()
    app.start_session(replay_path=fixture_wav, name="slow")

    started = time.monotonic()
    captured = app.capture.run_to_completion()
    capture_elapsed = time.monotonic() - started

    assert captured == expected_transmissions
    # Six clips at 0.25 s each is 1.5 s of engine time; capture must not have
    # waited for it.
    assert capture_elapsed < 1.0
    app.wait_for_processing(timeout=60)
    assert all(t.transcript for t in app.transmissions())
    app.stop_session()


def test_tags_bookmarks_and_notes_persist(app, fixture_wav):
    app.select_engines()
    app.start_session(replay_path=fixture_wav, name="annotate")
    app.run_replay()
    tx = app.transmissions()[0]

    app.set_tags(tx.id, ["urgent", "net-control"])
    app.bookmark(tx.id, True)
    app.correct(tx.id, notes="checked against the log")

    reloaded = app.store.get_transmission(tx.id)
    assert reloaded.tags == ["urgent", "net-control"]
    assert reloaded.bookmarked
    assert reloaded.notes == "checked against the log"
    assert app.search(tag="urgent")


def test_missing_audio_file_is_a_recoverable_error(config, store, fixture_wav):
    app = BabelFishRApp(config=config, store=store)
    app.transcription = MockTranscriptionEngine()
    app.translation = MockTranslationEngine()
    app.start_session(replay_path=fixture_wav, name="missing")
    app.capture.run_to_completion()
    app.wait_for_processing(timeout=30)

    tx = app.transmissions()[0]
    pathlib.Path(tx.audio_path).unlink()
    app.retry(tx.id)
    app.wait_for_processing(timeout=30)

    reloaded = app.store.get_transmission(tx.id)
    assert reloaded.state is ProcessingState.FAILED
    assert "missing" in reloaded.error.message
    app.stop_session()
