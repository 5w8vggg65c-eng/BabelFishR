"""Audio input sources.

Live capture and WAV replay implement the *same* interface and feed the *same*
pipeline, so anything that can be reproduced from a file can be tested without
hardware - which is the only way this project can be developed anywhere other
than in front of the radio.
"""

from __future__ import annotations

import abc
import dataclasses
import datetime as _dt
import logging
import queue
import threading
import time
from typing import Callable, Iterator, List, Optional

import numpy as np

from ..dsp.filters import dbfs, rms
from ..models import GAP_DRIVER_OVERFLOW, CaptureGap, utcnow
from . import coreaudio
from . import devices as _backend
from .devices import (AmbiguousInputDevice, AudioBackendUnavailable,
                      AudioDevice, DeviceIdentity, InputDeviceMissing,
                      find_device, resolve_input)
from .wavefile import read_wav

log = logging.getLogger(__name__)

CLIP_THRESHOLD = 0.999


@dataclasses.dataclass
class AudioBlock:
    """A contiguous chunk of mono audio, exactly as captured."""

    samples: np.ndarray
    sample_rate: int
    timestamp: _dt.datetime
    offset: float
    """Seconds since the source started."""

    start_frame: Optional[int] = None
    """Index of the first sample in the source's stream, counted from the
    start of capture, for a source that numbers its frames (live input).
    A jump between consecutive blocks is audio that was lost in between."""

    @property
    def duration(self) -> float:
        return self.samples.size / float(self.sample_rate or 1)

    @property
    def peak(self) -> float:
        return float(np.max(np.abs(self.samples))) if self.samples.size else 0.0

    @property
    def peak_dbfs(self) -> float:
        return dbfs(self.peak)

    @property
    def rms_dbfs(self) -> float:
        return dbfs(rms(self.samples))

    @property
    def clipped_samples(self) -> int:
        if not self.samples.size:
            return 0
        return int(np.count_nonzero(np.abs(self.samples) >= CLIP_THRESHOLD))

    @property
    def clipped(self) -> bool:
        return self.clipped_samples > 0


class AudioSource(abc.ABC):
    """Common interface for anything that produces audio blocks."""

    name: str = "source"
    sample_rate: int = 48_000

    @abc.abstractmethod
    def start(self) -> None:
        ...

    @abc.abstractmethod
    def stop(self) -> None:
        ...

    @abc.abstractmethod
    def read(self, timeout: float = 1.0) -> Optional[AudioBlock]:
        """Next block, or ``None`` on timeout / end of stream."""

    @property
    @abc.abstractmethod
    def running(self) -> bool:
        ...

    @property
    def finished(self) -> bool:
        """True when no further audio will ever arrive (files end; live does not)."""
        return False

    def close_intake(self) -> None:
        """Stop accepting new audio, at once and without blocking.

        Called at the Stop request, before anything is drained: what is
        already buffered stays readable, nothing arriving afterwards is
        added. Closing the device itself (which may block) is stop()'s job,
        done later off the caller's thread. A source that buffers nothing
        has nothing to do here."""

    def blocks(self, timeout: float = 1.0) -> Iterator[AudioBlock]:
        while self.running or not self.finished:
            block = self.read(timeout=timeout)
            if block is None:
                if self.finished:
                    return
                continue
            yield block

    def __enter__(self) -> "AudioSource":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


class ReplayAudioSource(AudioSource):
    """Feed a WAV file through the pipeline exactly as if it were live.

    ``realtime=True`` paces the blocks at wall-clock speed, which is what you
    want when exercising the UI; the default runs as fast as possible, which is
    what you want in tests.
    """

    def __init__(self, path: str, block_size: int = 2048, realtime: bool = False,
                 start_time: Optional[_dt.datetime] = None, loop: bool = False):
        self.path = str(path)
        self.block_size = int(block_size)
        self.realtime = realtime
        self.loop = loop
        self._samples, self.sample_rate = read_wav(self.path)
        self.name = f"replay:{self.path}"
        self._position = 0
        self._running = False
        self._finished = False
        self._start_time = start_time or utcnow()
        self._t0 = 0.0

    @property
    def duration(self) -> float:
        return self._samples.size / float(self.sample_rate or 1)

    def start(self) -> None:
        self._running = True
        self._finished = False
        self._position = 0
        self._t0 = time.monotonic()

    def stop(self) -> None:
        self._running = False

    @property
    def running(self) -> bool:
        return self._running

    @property
    def finished(self) -> bool:
        return self._finished

    def read(self, timeout: float = 1.0) -> Optional[AudioBlock]:
        if not self._running:
            return None
        if self._position >= self._samples.size:
            if self.loop:
                self._position = 0
            else:
                self._finished = True
                self._running = False
                return None

        chunk = self._samples[self._position:self._position + self.block_size]
        offset = self._position / float(self.sample_rate)
        self._position += chunk.size

        if self.realtime:
            target = self._t0 + offset
            delay = target - time.monotonic()
            if delay > 0:
                time.sleep(min(delay, timeout))

        return AudioBlock(
            samples=np.asarray(chunk, dtype=np.float64),
            sample_rate=self.sample_rate,
            timestamp=self._start_time + _dt.timedelta(seconds=offset),
            offset=offset,
        )


class LiveAudioSource(AudioSource):
    """PortAudio capture with reconnection after a device disappears.

    USB audio interfaces get unplugged, and a monitoring session should survive
    it: the stream is torn down, retried on a backoff, and the operator is told
    through ``on_status`` rather than the application simply going quiet.

    The input counts as lost when PortAudio says the stream stopped, when the
    device stops calling back for :attr:`stall_seconds`, or when CoreAudio no
    longer lists the chosen device. A quiet input is not lost: with the
    squelch closed the device keeps calling back (with quiet samples), and
    that is what is watched - never the level.
    """

    #: How often the watchdog looks at the input (seconds).
    watch_interval = 1.0
    #: No device callback for this long means the input stopped delivering
    #: audio (a USB device unplugged mid-stream can leave PortAudio's stream
    #: "active" with its callbacks simply stopped). At least ten blocks.
    stall_seconds = 2.5

    def __init__(self, device: Optional[str] = None, sample_rate: int = 48_000,
                 block_size: int = 2048, channels: int = 1,
                 on_status: Optional[Callable[[str, str], None]] = None,
                 reconnect: bool = True, max_queue_blocks: int = 512,
                 identity: Optional[DeviceIdentity] = None):
        self.device_selector = device
        self.identity = identity
        """The device the operator actually chose.

        Once capture has started this is always set, even when the caller only
        supplied a selector string, so reconnection can never wander onto a
        different device that happens to have inherited the old index.
        """

        self.sample_rate = int(sample_rate)
        self.block_size = int(block_size)
        self.channels = int(channels)
        self.on_status = on_status
        self.reconnect = reconnect
        self.device: Optional[AudioDevice] = None
        self.connection_log: List[tuple] = []
        """(utc timestamp, event, detail) for every connect and disconnect."""

        self.name = f"live:{device or 'default'}"

        self._queue: "queue.Queue[AudioBlock]" = queue.Queue(maxsize=max_queue_blocks)
        #: How many blocks may still be buffered when a run ends. The capture
        #: drains up to this many at Stop (CaptureService._drain_source), so
        #: audio the device delivered just before Stop reaches the final
        #: flush rather than being left in the queue.
        self.capacity = int(max_queue_blocks)
        self._stream = None
        self._running = False
        self._samples_seen = 0
        self._start_time: Optional[_dt.datetime] = None
        self._watchdog: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        #: Whether the device callback may still enqueue audio. Closed at the
        #: Stop request (close_intake), under the same lock the callback holds
        #: for its check-and-enqueue: once close_intake returns, no block can
        #: enter the queue, and the capture drains only audio delivered
        #: before Stop.
        self._intake_lock = threading.Lock()
        self._intake_open = False
        #: Overflow accounting, counted in the device callback at the moment
        #: a block is discarded: plain integer increments under the lock the
        #: callback already holds for its enqueue - no I/O, no logging, no
        #: allocation. Reset at start(); they describe the current run.
        self.dropped_blocks = 0
        self.dropped_frames = 0
        self.overflow_count = 0
        #: PortAudio status flags seen in the callback; reported (logged,
        #: on_status) by the reading thread, never from the callback.
        self._status_count = 0
        self._status_reported = 0
        self._last_status = None
        # Consumer side (the thread that calls read()): where the stream is
        # expected to continue, and the gaps found but not yet taken.
        self._next_frame = 0
        self._located_frames = 0
        self._gaps: List[CaptureGap] = []
        #: Driver-reported overflows (overflow_count, counted in the
        #: callback) already handed to the capture thread as records, and
        #: when the last such record was made (monotonic).
        self._overflows_taken = 0
        self._overflow_taken_at: Optional[float] = None
        #: When the device last called back (monotonic); set when a stream
        #: opens. Written by the callback, read by the watchdog.
        self._last_callback = 0.0
        #: PortAudio streams this source opened and has not yet closed, by
        #: id: each is counted with devices.note_stream_opened until its
        #: close succeeds, so PortAudio is never re-initialised under a
        #: live handle. A stream whose close failed waits here to be closed
        #: again (_retry_unreleased).
        self._counted: set = set()
        self._unreleased: list = []

    # -- lifecycle -------------------------------------------------------
    def start(self) -> None:
        try:
            import sounddevice  # type: ignore # noqa: F401
        except Exception as exc:  # noqa: BLE001
            raise AudioBackendUnavailable(
                "sounddevice/PortAudio is not available. Install the audio extra "
                "(pip install 'babelfishr[audio]'), or use replay mode."
            ) from exc

        self.device = self._resolve_device()
        # Pin the identity of whatever we actually opened. From here on the
        # only thing that can be reconnected to is this exact device.
        if self.identity is None or self.identity.empty:
            self.identity = self.device.identity
        self.name = f"live:{self.device.name}"
        self._stop_event.clear()
        self._start_time = utcnow()
        self._samples_seen = 0
        with self._intake_lock:
            self.dropped_blocks = 0
            self.dropped_frames = 0
            self.overflow_count = 0
            self._status_count = self._status_reported = 0
            self._last_status = None
            self._next_frame = 0
            self._located_frames = 0
            self._gaps = []
            self._overflows_taken = 0
            self._overflow_taken_at = None
            self._intake_open = True
        self._open_stream()
        self._running = True
        if self.reconnect:
            self._watchdog = threading.Thread(target=self._watch, daemon=True,
                                              name="babelfishr-audio-watchdog")
            self._watchdog.start()

    def _resolve_device(self) -> AudioDevice:
        """The one device this source is allowed to open.

        Once an identity is pinned this goes through :func:`resolve_identity`,
        which matches on the CoreAudio UID or on the full composite identity
        and never on the PortAudio index - so the device is still found after
        it comes back on a different index, and a different device that
        inherits the old index is not mistaken for it.
        """
        if self.identity is not None and not self.identity.empty:
            resolution = resolve_input(self.identity)
            if resolution.ambiguous:
                # Fail closed. An earlier version opened the first candidate
                # and logged a warning, which meant an operator who selected
                # the second of two identical interfaces was recorded from the
                # first and never told in a way that stopped them.
                self._notify("ambiguous-device", (
                    f"{len(resolution.candidates)} connected inputs are "
                    f"indistinguishable from {self.identity.describe()}; "
                    f"refusing to guess"))
                raise AmbiguousInputDevice(self.identity, resolution.candidates)
            if resolution.device is None:
                raise InputDeviceMissing(self.identity)
            return resolution.device

        device = find_device(self.device_selector)
        if device is None:
            raise AudioBackendUnavailable(
                f"no usable input device matching {self.device_selector!r}. "
                "Run 'babelfishr devices' to see what is available.")
        return device

    def _open_stream(self) -> None:
        import sounddevice as sd  # type: ignore

        assert self.device is not None
        # Under the backend lock and counted, so PortAudio's device list is
        # never re-read underneath an open stream (devices.refresh_backend).
        # Input only: nothing here ever opens an output.
        with _backend.backend_lock():
            stream = sd.InputStream(
                device=self.device.index,
                channels=min(self.channels, self.device.max_input_channels),
                samplerate=self.sample_rate,
                blocksize=self.block_size,
                dtype="float32",
                callback=self._callback,
            )
            # From here a PortAudio handle exists: counted until it closes.
            _backend.note_stream_opened()
            self._counted.add(id(stream))
            self._last_callback = time.monotonic()
            try:
                stream.start()
            except Exception:
                self._release(stream)
                raise
            self._stream = stream
        self._notify("connected", f"capturing from {self.device.name}")

    def _callback(self, indata, frames, time_info, status) -> None:
        """PortAudio realtime thread: do the minimum and never block.

        No file or store I/O, no logging, no status callback here: a status
        flag is only counted (read() reports it), and an overflow is only
        counted (read() locates the gap, the capture thread records it)."""
        self._last_callback = time.monotonic()
        if status:
            if getattr(status, "input_overflow", False):
                self.overflow_count += 1
            self._last_status = status
            self._status_count += 1
        data = np.asarray(indata, dtype=np.float64)
        mono = data.mean(axis=1) if data.ndim > 1 else data
        start = self._samples_seen
        offset = start / float(self.sample_rate)
        self._samples_seen += mono.size
        block = AudioBlock(
            samples=mono.copy(), sample_rate=self.sample_rate,
            timestamp=(self._start_time or utcnow()) + _dt.timedelta(seconds=offset),
            offset=offset, start_frame=start,
        )
        with self._intake_lock:
            if not self._intake_open:
                return                 # after Stop: not part of this run
            try:
                self._queue.put_nowait(block)
                return
            except queue.Full:
                pass
            # Better to lose the oldest block than to stall the audio
            # callback - but every frame of it is counted, here, at the drop.
            try:
                oldest = self._queue.get_nowait()
            except queue.Empty:        # the reader emptied it meanwhile
                oldest = None
            if oldest is not None:
                self.dropped_blocks += 1
                self.dropped_frames += oldest.samples.size
            try:
                self._queue.put_nowait(block)
            except queue.Full:         # pragma: no cover - only this thread puts
                self.dropped_blocks += 1
                self.dropped_frames += block.samples.size

    def close_intake(self) -> None:
        with self._intake_lock:
            self._intake_open = False

    def _input_lost(self) -> str:
        """Why the open input is not delivering audio, or "" while it is.

        Callbacks and presence only. Silence is not a reason: a quiet input
        keeps calling back and stays connected."""
        stream = self._stream
        if stream is None or not getattr(stream, "active", False):
            return "input device stopped"
        stalled = time.monotonic() - self._last_callback
        limit = max(self.stall_seconds,
                    10.0 * self.block_size / float(self.sample_rate or 1))
        if stalled > limit:
            return f"no audio callbacks from the device for {stalled:.1f} s"
        uid = self.identity.uid if self.identity is not None else ""
        if uid:
            present = coreaudio.present_input_uids()
            # None is "CoreAudio could not say": not a disconnection.
            if present is not None and uid not in present:
                return "the device is no longer connected"
        return ""

    def _reanchor_time(self) -> None:
        """After a reconnection the sample count no longer measures wall
        time (nothing was counted while the input was gone), so the next
        block is stamped with the time it actually arrives. The detector
        sees that jump as a break in the stream and closes what was open
        there; the connection log says when the input was away."""
        self._start_time = utcnow() - _dt.timedelta(
            seconds=self._samples_seen / float(self.sample_rate))

    def _watch(self) -> None:
        """Reopen the stream if the device goes away mid-session: only that
        same device, never another in its place."""
        backoff = 1.0
        lost = False
        rescan = False
        while not self._stop_event.wait(self.watch_interval):
            if not lost:
                reason = self._input_lost()
                if not reason:
                    continue
                lost = True
                self._notify("disconnected",
                             f"{reason}; waiting for this same device")
            try:
                self._close_stream()
                self._retry_unreleased()
                if rescan:
                    # The previous attempt failed with the device listed: the
                    # entry PortAudio holds for it may be stale.
                    _backend.refresh_backend(force=True)
                # Only ever the same device. resolve_input matches the saved
                # identity and returns nothing rather than something else, so
                # a missing radio interface keeps the session silent instead
                # of quietly switching to the laptop microphone. Listing
                # re-reads PortAudio's devices when CoreAudio's changed.
                self.device = self._resolve_device()
                self._reanchor_time()
                self._open_stream()
                self._notify("reconnected", f"resumed on {self.device.name}")
                lost = rescan = False
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001
                self._notify("reconnect-failed", str(exc))
                rescan = not isinstance(exc, (InputDeviceMissing,
                                              AmbiguousInputDevice))
                if self._stop_event.wait(backoff):
                    break
                backoff = min(backoff * 2, 30.0)

    def _close_stream(self) -> None:
        stream, self._stream = self._stream, None
        if stream is None:
            return
        self._release(stream)

    def _release(self, stream) -> bool:
        """Stop and close one stream; True once its handle is released.

        Close is attempted even when stop fails (an unplugged device often
        fails the stop). The stream stops counting as open - which is what
        allows PortAudio's device list to be re-read - only when close
        succeeds; a stream that would not close stays counted and is closed
        again later (_retry_unreleased)."""
        with _backend.backend_lock():
            try:
                stream.stop()
            except Exception as exc:  # noqa: BLE001 - close regardless
                log.debug("error stopping stream: %s", exc)
            try:
                stream.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("the input stream could not be closed (%s); the "
                            "device list is not re-read while it is open", exc)
                if stream not in self._unreleased:
                    self._unreleased.append(stream)
                return False
            if stream in self._unreleased:
                self._unreleased.remove(stream)
            if id(stream) in self._counted:
                self._counted.discard(id(stream))
                _backend.note_stream_closed()
            return True

    def _retry_unreleased(self) -> None:
        """Close again any stream whose close failed before."""
        for stream in list(self._unreleased):
            self._release(stream)

    def stop(self) -> None:
        self.close_intake()            # idempotent; already closed at Stop
        self._running = False
        self._stop_event.set()
        self._close_stream()
        if self._watchdog is not None:
            self._watchdog.join(timeout=2.0)
            self._watchdog = None
        self._retry_unreleased()
        self._notify("stopped", "capture stopped")

    @property
    def running(self) -> bool:
        return self._running

    def read(self, timeout: float = 1.0) -> Optional[AudioBlock]:
        self._report_status()
        try:
            block = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        self._locate_gap(block)
        return block

    def _report_status(self) -> None:
        """Stream status flags the callback counted, reported here, off the
        realtime thread (it must neither log nor call out)."""
        count = self._status_count
        if count != self._status_reported:
            self._status_reported = count
            status = self._last_status
            if status is not None:
                self._notify("stream-status", str(status))

    def _locate_gap(self, block: AudioBlock) -> None:
        """Consumer side: a block that does not start where the previous one
        ended follows audio the callback discarded. Exact, because every
        delivered block is numbered and each one is either read or dropped."""
        start = block.start_frame
        if start is None:
            return
        if start > self._next_frame:
            missing = start - self._next_frame
            offset = self._next_frame / float(self.sample_rate)
            self._gaps.append(CaptureGap(
                frames=missing, sample_rate=self.sample_rate,
                start_frame=self._next_frame,
                started_at=((self._start_time or utcnow())
                            + _dt.timedelta(seconds=offset)),
                # Frames are exact; the block count is derived from the
                # stream's fixed callback size (dropped_blocks is the
                # callback's exact running total).
                blocks=max(1, round(missing / float(self.block_size or missing)))))
            self._located_frames += missing
        self._next_frame = max(self._next_frame, start + block.samples.size)

    def take_capture_gaps(self, final: bool = False) -> List[CaptureGap]:
        """Gaps found since the last call, in stream order. Called by the
        capture thread, which records them.

        ``final`` at the end of a run: frames the callback counted as dropped
        that no read could place (their successor was never read) are
        returned as one unplaced gap, so the total always equals what was
        actually discarded."""
        gaps, self._gaps = self._gaps, []
        if final:
            self._report_status()
            unplaced = self.dropped_frames - self._located_frames
            if unplaced > 0:
                gaps.append(CaptureGap(frames=unplaced,
                                       sample_rate=self.sample_rate))
                self._located_frames += unplaced
        driver = self._take_driver_overflows(final)
        if driver is not None:
            gaps.append(driver)
        return gaps

    #: Driver-reported overflows are coalesced into at most one record per
    #: this many seconds (a driver overflowing on every callback would
    #: otherwise write a row per block); the end of the run takes the rest.
    driver_overflow_record_interval = 1.0

    def _take_driver_overflows(self, final: bool) -> Optional[CaptureGap]:
        """Input overflows the driver reported (PortAudio ``input_overflow``,
        counted in the callback) since the last record, as one record of
        unknown duration and position - the driver says audio was lost, not
        how much or where, so no duration is made up."""
        count = self.overflow_count
        new = count - self._overflows_taken
        if new <= 0:
            return None
        now = time.monotonic()
        last = self._overflow_taken_at
        if (not final and last is not None
                and now - last < self.driver_overflow_record_interval):
            return None
        self._overflows_taken = count
        self._overflow_taken_at = now
        return CaptureGap(frames=None, sample_rate=self.sample_rate,
                          reason=GAP_DRIVER_OVERFLOW, overflows=new)

    def _notify(self, kind: str, message: str) -> None:
        log.debug("audio %s: %s", kind, message)
        # Disconnections and recoveries are recorded with times, because after
        # the fact the operator needs to know exactly which minutes of a watch
        # were not being received. An ambiguous device belongs in that log for
        # the same reason: those minutes were not received either.
        if kind in ("connected", "disconnected", "reconnected",
                    "reconnect-failed", "stopped", "ambiguous-device"):
            self.connection_log.append((utcnow(), kind, message))
            log.info("audio input %s: %s", kind, message)
        if self.on_status is not None:
            try:
                self.on_status(kind, message)
            except Exception:  # noqa: BLE001 - a bad callback must not kill audio
                log.exception("audio status callback failed")


class CallbackAudioSource(AudioSource):
    """Programmatic source used by tests and by the calibration workflow."""

    def __init__(self, sample_rate: int = 48_000, name: str = "callback"):
        self.sample_rate = int(sample_rate)
        self.name = name
        self._queue: "queue.Queue[Optional[AudioBlock]]" = queue.Queue()
        self._running = False
        self._finished = False
        self._samples_seen = 0
        self._start_time = utcnow()

    def start(self) -> None:
        self._running = True
        self._finished = False

    def stop(self) -> None:
        self._running = False
        self._queue.put(None)

    @property
    def running(self) -> bool:
        return self._running

    @property
    def finished(self) -> bool:
        return self._finished

    def push(self, samples: np.ndarray) -> None:
        offset = self._samples_seen / float(self.sample_rate)
        self._samples_seen += np.asarray(samples).size
        self._queue.put(AudioBlock(
            samples=np.asarray(samples, dtype=np.float64),
            sample_rate=self.sample_rate,
            timestamp=self._start_time + _dt.timedelta(seconds=offset),
            offset=offset,
        ))

    def read(self, timeout: float = 1.0) -> Optional[AudioBlock]:
        try:
            block = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        if block is None:
            self._finished = True
            return None
        return block


def open_source(spec: str, **kwargs) -> AudioSource:
    """Build a source from a short spec string.

    ``replay:/path/to.wav`` - file replay; ``live:2`` or ``live:USB Audio`` -
    capture from a device; a bare path is treated as replay.
    """
    text = str(spec)
    if text.startswith("replay:"):
        return ReplayAudioSource(text[len("replay:"):], **kwargs)
    if text.startswith("live:"):
        selector = text[len("live:"):] or None
        return LiveAudioSource(device=selector, **kwargs)
    if text in ("live", "default"):
        return LiveAudioSource(device=None, **kwargs)
    return ReplayAudioSource(text, **kwargs)
