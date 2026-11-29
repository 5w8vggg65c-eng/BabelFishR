"""Cancelling an export inside one large recording, and at the last moment
before a Session bundle is published; failures part-way through.

Recordings are copied - and, for a ZIP, compressed - in pieces of at most
export.COPY_CHUNK bytes with the cancel check before each, so Cancel waits
for one piece, never for the rest of a long recording. Here the copy of one
large synthetic recording is parked between two pieces (the folder and ZIP
bundles' copy, the ZIP's compression of it, and a single clip), cancelled
while parked, and must stop at that boundary: no further piece is written,
the private 0700 staging is removed, whatever was at or beside the
destination - including files changed meanwhile - is untouched, and the
source WAV keeps its hash. A retry then succeeds with outputs identical to
their sources by SHA-256. The last cancel check before a bundle's
publication is found by counting, and cancelling exactly there publishes
nothing. A failure part-way through a large copy leaves nothing either.
"""

from __future__ import annotations

import errno
import hashlib
import json
import pathlib
import threading
import types

import numpy as np
import pytest

from babelfishr import export
from babelfishr.audio.wavefile import write_wav
from test_export_safety import make_run, read_bundle

SR = 48_000
CHUNK = 64 * 1024
HOLD_AFTER = 8                     # pieces written before the copy is parked
STAGING = ".babelfishr-export-"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256(path) -> str:
    return sha256_bytes(pathlib.Path(path).read_bytes())


def snapshot(folder: pathlib.Path) -> dict:
    """Every file under *folder* except export staging: {relative: bytes}."""
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*")
            if p.is_file() and not any(part.startswith(STAGING)
                                       for part in p.relative_to(folder).parts)}


def staging_left(folder: pathlib.Path) -> list:
    return [p.name for p in folder.iterdir() if p.name.startswith(STAGING)]


def bundle_audio_hashes(bundle: pathlib.Path) -> dict:
    """{transmission id: SHA-256} of the audio a bundle (folder or ZIP) holds."""
    files = read_bundle(bundle)
    manifest = json.loads(files["session.json"])
    return {tx_id: sha256_bytes(files[relative])
            for tx_id, relative in manifest["audio_files"].items()}


@pytest.fixture
def run(store, tmp_path, monkeypatch):
    """A stored run whose first recording is a large synthetic WAV."""
    monkeypatch.setattr(export, "COPY_CHUNK", CHUNK)
    txs = make_run(store, tmp_path / "rec")
    big = pathlib.Path(txs[0].audio_path)
    write_wav(str(big), np.random.default_rng(3).uniform(-0.5, 0.5, SR * 60), SR)
    assert big.stat().st_size > 40 * CHUNK
    out = tmp_path / "out"
    out.mkdir()
    return types.SimpleNamespace(txs=txs, big=big, out=out, sources={
        t.id: sha256(t.audio_path) for t in txs},
        bundled=f"{txs[0].id}{big.suffix}")          # its name inside a bundle


def park(monkeypatch, name, is_large, fail=False):
    """Wrap one of export's bounded loops (_copy_recording or _zip_member):
    for the large recording, after HOLD_AFTER pieces its next cancel check
    parks until released (or, with *fail*, raises a disk-full error), then
    the export's own check runs. ``pieces`` counts checks passed before the
    hold; ``after`` counts every check from the release on - one per piece
    the loop goes on to attempt - so a loop that kept copying after the
    cancel shows here even if it swallowed the cancel."""
    real = getattr(export, name)
    position = {"_copy_recording": 2, "_zip_member": 3}[name]
    state = types.SimpleNamespace(held=threading.Event(), release=threading.Event(),
                                  pieces=0, after=0)

    def wrapper(*args, **kwargs):
        args = list(args)
        if not is_large(args):
            return real(*args, **kwargs)
        check = args[position]

        def parking_check():
            if state.release.is_set():
                state.after += 1
            elif state.pieces == HOLD_AFTER:
                if fail:
                    raise OSError(errno.ENOSPC, "No space left on device")
                state.held.set()
                assert state.release.wait(30), "the parked copy was never released"
                state.after += 1
            check()                        # raises ExportCancelled once cancelled
            state.pieces += 1              # a piece is now read and written

        args[position] = parking_check
        return real(*args, **kwargs)

    monkeypatch.setattr(export, name, wrapper)
    return state


def start(job):
    outcome = {}

    def target():
        try:
            outcome["result"] = job()
        except BaseException as exc:  # noqa: BLE001 - examined by the test
            outcome["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, outcome


# Where the copy is parked, and what is exported.
CASES = {
    "folder": ("_copy_recording", False),
    "zip-copy": ("_copy_recording", True),
    "zip-compress": ("_zip_member", True),
}


def _existing(run, archive):
    """Something already at the destination, and a neighbour."""
    dest = run.out / "bundle"
    if archive:
        (run.out / "bundle.zip").write_bytes(b"an older archive")
    else:
        dest.mkdir()
        (dest / "keep.txt").write_text("an older bundle")
    (run.out / "notes.txt").write_text("the operator's own file")
    return dest


@pytest.mark.parametrize("case", sorted(CASES))
def test_cancel_inside_one_large_recording_stops_at_the_next_piece(
        store, run, monkeypatch, case):
    loop, archive = CASES[case]
    big = run.big
    is_large = ((lambda a: pathlib.Path(a[0]) == big) if loop == "_copy_recording"
                else (lambda a: pathlib.Path(a[1]).name == run.bundled))
    state = park(monkeypatch, loop, is_large)
    dest = _existing(run, archive)
    before = snapshot(run.out)
    cancel = threading.Event()
    thread, outcome = start(lambda: export.export_session(
        store, "run1", str(dest), archive=archive, cancelled=cancel.is_set))

    assert state.held.wait(30), "the copy of the large recording never reached the hold"
    (staging,) = [run.out / name for name in staging_left(run.out)]
    assert staging.stat().st_mode & 0o777 == 0o700
    if loop == "_copy_recording":
        (partial,) = list(staging.rglob(run.bundled))
        assert partial.stat().st_size == HOLD_AFTER * CHUNK < big.stat().st_size
    else:
        (zipped,) = list(staging.glob("*.zip"))
        assert zipped.exists()
    # Changed by someone else while the export runs: still not touched.
    (run.out / "notes.txt").write_text("edited while the export ran")
    before["notes.txt"] = b"edited while the export ran"

    cancel.set()
    state.release.set()
    thread.join(10)
    assert not thread.is_alive(), "Cancel waited for the rest of the recording"
    assert isinstance(outcome.get("error"), export.ExportCancelled), outcome
    assert (state.pieces, state.after) == (HOLD_AFTER, 1), \
        f"the copy went on after the cancel: {state}"
    assert staging_left(run.out) == []
    assert snapshot(run.out) == before
    assert {t.id: sha256(t.audio_path) for t in run.txs} == run.sources

    # A retry completes, beside what was there, with identical audio.
    published = pathlib.Path(export.export_session(store, "run1", str(dest),
                                                   archive=archive))
    assert bundle_audio_hashes(published) == run.sources
    assert {k: v for k, v in snapshot(run.out).items()
            if not k.startswith(published.name)} == before
    assert staging_left(run.out) == []


def test_cancel_inside_one_large_clip_stops_at_the_next_piece(store, run, monkeypatch):
    big = run.big
    state = park(monkeypatch, "_copy_recording", lambda a: pathlib.Path(a[0]) == big)
    chosen = run.out / "clip.wav"
    chosen.write_bytes(b"older clip")
    confirmed = export.confirmed_file(chosen)
    before = snapshot(run.out)
    cancel = threading.Event()
    thread, outcome = start(lambda: export.export_transmission_audio(
        run.txs[0], str(chosen), cancelled=cancel.is_set, confirmed=confirmed))

    assert state.held.wait(30)
    (staging,) = [run.out / name for name in staging_left(run.out)]
    (partial,) = list(staging.iterdir())
    assert staging.stat().st_mode & 0o777 == 0o700
    assert partial.stat().st_mode & 0o777 == 0o600
    assert partial.stat().st_size == HOLD_AFTER * CHUNK < big.stat().st_size
    cancel.set()
    state.release.set()
    thread.join(10)
    assert not thread.is_alive()
    assert isinstance(outcome.get("error"), export.ExportCancelled), outcome
    assert (state.pieces, state.after) == (HOLD_AFTER, 1), \
        f"the copy went on after the cancel: {state}"
    assert staging_left(run.out) == [] and snapshot(run.out) == before
    assert sha256(big) == run.sources[run.txs[0].id]

    published = export.export_transmission_audio(
        run.txs[0], str(chosen), confirmed=export.confirmed_file(chosen))
    assert sha256(published) == run.sources[run.txs[0].id]


@pytest.mark.parametrize("archive", [False, True], ids=["folder", "zip"])
def test_cancel_at_the_last_check_before_a_bundle_is_published(
        store, run, monkeypatch, archive):
    real_publish = export._publish
    calls, published_at = [], []

    def publish(*args, **kwargs):
        published_at.append(len(calls))
        return real_publish(*args, **kwargs)

    monkeypatch.setattr(export, "_publish", publish)

    def counting():
        calls.append(1)
        return False

    # Counted on a complete export: the checks made before publication.
    first = pathlib.Path(export.export_session(store, "run1", str(run.out / "first"),
                                               archive=archive, cancelled=counting))
    (last,) = published_at
    assert last == len(calls) > HOLD_AFTER, "a cancel check came after publication"
    assert bundle_audio_hashes(first) == run.sources

    dest = _existing(run, archive)
    before = snapshot(run.out)
    calls.clear()
    published_at.clear()

    def at_the_last_check():
        calls.append(1)
        return len(calls) == last

    with pytest.raises(export.ExportCancelled):
        export.export_session(store, "run1", str(dest), archive=archive,
                              cancelled=at_the_last_check)
    assert len(calls) == last and published_at == []
    assert staging_left(run.out) == [] and snapshot(run.out) == before
    assert {t.id: sha256(t.audio_path) for t in run.txs} == run.sources


@pytest.mark.parametrize("case", sorted(CASES) + ["clip"])
def test_a_failure_inside_one_large_recording_leaves_nothing(store, run, monkeypatch,
                                                             case):
    big = run.big
    loop, archive = CASES.get(case, ("_copy_recording", False))
    is_large = ((lambda a: pathlib.Path(a[0]) == big) if loop == "_copy_recording"
                else (lambda a: pathlib.Path(a[1]).name == run.bundled))
    state = park(monkeypatch, loop, is_large, fail=True)
    if case == "clip":
        chosen = run.out / "clip.wav"
        chosen.write_bytes(b"older clip")
        before = snapshot(run.out)
        with pytest.raises(OSError):
            export.export_transmission_audio(run.txs[0], str(chosen),
                                             confirmed=export.confirmed_file(chosen))
    else:
        dest = _existing(run, archive)
        before = snapshot(run.out)
        with pytest.raises(OSError):
            export.export_session(store, "run1", str(dest), archive=archive)
    assert state.pieces == HOLD_AFTER
    assert staging_left(run.out) == [] and snapshot(run.out) == before
    assert {t.id: sha256(t.audio_path) for t in run.txs} == run.sources
