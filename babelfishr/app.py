"""Application facade: one object the CLI and the GUI both drive.

Owns the store, the engines, the session lifecycle and the two thread pools, so
neither front-end has to know how they fit together.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import pathlib
import threading
import time
from typing import Any, Dict, List, Optional

from .audio.devices import (AmbiguousInputDevice, AudioDevice, DeviceIdentity,
                            DeviceMatch, InputDeviceMissing, InputNotSelected,
                            backend_status, find_device, list_input_devices,
                            resolve_identity, resolve_input, unique_labels)
from .audio.source import AudioSource, LiveAudioSource, ReplayAudioSource
from .config import Config
from .models import (ProcessingState, RadioProfile, Session, SourceLanguageMode,
                     Transmission, utcnow)
from .pipeline import (CaptureService, EventBus, PipelineState,
                       ProcessingPipeline, ProcessingStopped,
                       mark_processing_stopped)
from .providers import (EngineUnavailable, Glossary, TranscriptionEngine,
                        TranslationEngine, build_transcription_engine,
                        build_translation_engine, is_placeholder)
from .portable import PortableTranscripts, sidecar_path
from .savepath import SavePathError, SavePathInfo
from .storage import Store

log = logging.getLogger(__name__)

#: A saved selection names the SDR receiver, which BabelFishR does not
#: include. Shown instead of starting; the receiver settings are kept.
RECEIVER_NOT_INCLUDED = (
    "Choose an audio input. The saved settings select the SDR receiver, "
    "which BabelFishR does not include (it is part of KingFishR). The "
    "receiver settings are kept unchanged. BabelFishR will not record from "
    "the microphone, the system default or any other input in its place: "
    "choose the input you want to monitor before starting.")


#: Sentinel: "the caller said nothing", which is not "the caller said all".
_UNSCOPED = object()


class ModeChangeRefused(RuntimeError):
    """The operating mode was not changed, and nothing else changed either.

    Raised rather than returned so a caller cannot ignore it and leave the
    badge, the combo box and ``config.mode`` disagreeing with the engines that
    are actually loaded.
    """


class ProcessingBusy(RuntimeError):
    """An operation was refused because saved-recording work is in flight."""


#: How long a switch to a network-restricted mode waits for transfers that
#: were already running to stop before it is declined.
MODE_SETTLE_TIMEOUT = 30.0


def transfer_still_running_message(target, active: str = "") -> str:
    what = f" ({active})" if active else ""
    return (f"A download is still finishing{what}; {target.title} was not "
            f"turned on. The mode is unchanged. Cancel the download or wait "
            f"for it to end, then choose {target.title} again.")


class ModeTransition:
    """A requested mode change, from the request until it took effect or was
    declined.

    A switch to a network-restricted mode holds the transfer gate closed from
    the request on (no new transfer may begin), asks the running ones to
    cancel, and commits - shows and persists the mode - only once every one
    has settled. ``poll()`` never blocks (the GUI calls it from a timer);
    ``wait()`` blocks up to the deadline (the CLI and library path).
    """

    PENDING = "pending"
    DONE = "done"
    DECLINED = "declined"
    ABANDONED = "abandoned"

    def __init__(self, app: "BabelFishRApp", target, persist: bool,
                 timeout: float, restriction=None, state: str = PENDING,
                 message: str = ""):
        self._app = app
        self.target = target
        self.persist = persist
        self.deadline = time.monotonic() + max(0.0, timeout)
        self._restriction = restriction
        self.state = state
        self.message = message
        if state != self.PENDING and restriction is not None:
            restriction.release()

    @property
    def pending(self) -> bool:
        return self.state == self.PENDING

    def poll(self) -> str:
        if self.state != self.PENDING:
            return self.state
        transfers = self._app.transfers
        if not transfers.busy:
            # The gate is closed, so nothing can register between this check
            # and the commit: the new mode is never shown over a transfer.
            try:
                self._app._commit_mode(self.target, self.persist)
            except ModeChangeRefused as exc:
                self._finish(self.DECLINED, str(exc))
            else:
                self._finish(self.DONE, "")
        elif time.monotonic() >= self.deadline:
            self._finish(self.DECLINED, transfer_still_running_message(
                self.target, transfers.describe_active()))
        return self.state

    def wait(self) -> str:
        while self.state == self.PENDING:
            self._app.transfers.wait_settled(
                max(0.0, self.deadline - time.monotonic()))
            self.poll()
        return self.state

    def abandon(self, message: str) -> None:
        if self.state == self.PENDING:
            self._finish(self.ABANDONED, message)

    def _finish(self, state: str, message: str) -> None:
        self.state = state
        self.message = message
        if self._restriction is not None:
            self._restriction.release()
        if self._app._mode_transition is self:
            self._app._mode_transition = None


@dataclasses.dataclass
class EngineSummary:
    """What the UI must show the operator before a session starts."""

    mode: Any = None
    transcription: str = "none"
    translation: str = "none"
    transcription_placeholder: bool = False
    translation_placeholder: bool = False
    privacy_notices: List[str] = dataclasses.field(default_factory=list)
    warnings: List[str] = dataclasses.field(default_factory=list)

    @property
    def sends_data_offsite(self) -> bool:
        return bool(self.privacy_notices)

    def to_dict(self) -> Dict[str, Any]:
        d = dataclasses.asdict(self)
        d["sends_data_offsite"] = self.sends_data_offsite
        return d


class _FinalCleanup:
    """Runs the last step of shutdown on a thread of its own, once at a time.

    ``started`` is set the moment the first attempt begins and never cleared:
    from then on the store may close at any instant, so the owner must stop
    reading it before starting this. A failure is recorded, not hidden, and a
    later ``start()`` retries; a call while an attempt is running does
    nothing, so repeated Quit requests cannot overlap.
    """

    def __init__(self, run):
        self._run = run
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.started = False
        self.done = False
        self.error: Optional[BaseException] = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self.running or self.done:
                return
            self.started = True
            self._thread = threading.Thread(target=self._attempt, daemon=True,
                                            name="babelfishr-cleanup")
            self._thread.start()

    def _attempt(self) -> None:
        try:
            self._run()
            self.error = None
            self.done = True
        except Exception as exc:  # noqa: BLE001 - recorded, reported, retried
            log.exception("final cleanup failed")
            self.error = exc

    def join(self, timeout: Optional[float] = None) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)


class _SessionEnd:
    """Records the end of one run off the caller's thread, once, tracked.

    The Session identity and the ending time are captured at Stop, so a
    write that lands later cannot close the wrong run or stamp the wrong
    moment. A failure is recorded, not hidden, and ``start()`` retries; a
    call while an attempt is running does nothing.
    """

    def __init__(self, store: Store, session_id: str, ended_at,
                 stopped_ids=(), events: Optional[EventBus] = None,
                 in_flight=lambda tx_id: False,
                 claims: Optional[threading.Lock] = None):
        self.store = store
        self.session_id = session_id
        self.ended_at = ended_at
        #: The run's recordings taken out of the processing queue at Stop:
        #: marked saved-not-processed here, off the window's thread.
        self.stopped_ids = list(stopped_ids)
        self.events = events
        #: True while any processor holds the id - a manual Transcribe
        #: anyway / Retry the operator started after Stop. Such a row is the
        #: job's to write, never this marker's.
        self.in_flight = in_flight
        #: Held for each row's check-read-write here, and by manual
        #: admission (BabelFishRApp.retry / transcribe_anyway) while it saves
        #: and registers its job: a manual job is either in flight when this
        #: checks (skipped), already finished (terminal: skipped), or admitted
        #: only after this row's write (and then clears the marker itself).
        self.claims = claims or threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.done = False
        self.error: Optional[BaseException] = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._lock:
            if self.running or self.done:
                return
            self._thread = threading.Thread(target=self._attempt, daemon=True,
                                            name="babelfishr-session-end")
            self._thread.start()

    def _attempt(self) -> None:
        try:
            for tx_id in self.stopped_ids:
                with self.claims:
                    if self.in_flight(tx_id):
                        continue       # a manual job holds it: its row to write
                    tx = self.store.get_transmission(tx_id)
                    if tx is None or tx.state.is_terminal:
                        continue       # gone, or already processed (manually)
                    mark_processing_stopped(tx, self.session_id)
                    self.store.save_transmission(tx)
                    if self.events is not None:
                        # Tagged with the stopped run: the window shows it
                        # only as a stopped indicator on a row already shown.
                        self.events.publish("updated", tx, run=self.session_id)
            self.store.close_session(self.session_id, ended_at=self.ended_at)
            self.error = None
            self.done = True
        except Exception as exc:  # noqa: BLE001 - recorded, reported, retried
            log.exception("recording the end of run %s failed", self.session_id)
            self.error = exc

    def join(self, timeout: Optional[float] = None) -> None:
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)


class BabelFishRApp:
    """Coordinates capture, processing and storage for one monitoring session."""

    def __init__(self, config: Optional[Config] = None,
                 store: Optional[Store] = None):
        self.config = config or Config.load()
        self.store = store or Store(self.config.database,
                                    recordings_dir=self.config.recording.directory)
        self.events = EventBus()
        self.glossary = self._load_glossary()
        # Every network transfer in the process registers here; a switch to
        # a restricted mode waits on it (see ModeTransition).
        from .transfers import registry as _transfer_registry

        self.transfers = _transfer_registry()
        self.mode_settle_timeout = MODE_SETTLE_TIMEOUT
        self._mode_transition: Optional[ModeTransition] = None
        #: Why the mode in force could not be saved, or "" once it is saved.
        #: The mode is enforced in this session either way (see _save_mode).
        self.mode_save_error = ""

        self.transcription: Optional[TranscriptionEngine] = None
        self.translation: Optional[TranslationEngine] = None
        self.session: Optional[Session] = None
        self.profile: Optional[RadioProfile] = None
        self.capture: Optional[CaptureService] = None
        self.pipeline: Optional[ProcessingPipeline] = None
        # Processing a recording that is already on disk has nothing to do
        # with monitoring. This pipeline exists so "Transcribe anyway" and
        # Retry work after the session has stopped, and after a relaunch.
        self.standalone_pipeline: Optional[ProcessingPipeline] = None
        # The mode each pipeline was built under. An engine chosen in
        # Online/Setup may be cloud-capable; reusing it after a switch to
        # Field Offline would send audio off the machine in the one mode that
        # promises it never will.
        self._standalone_mode = None
        self._session_mode = None
        #: Processors whose workers outlived a stop. Kept, not forgotten: while
        #: one is here nothing it can still reach (its engines, the store) is
        #: closed under it, no mode changes, and nothing new starts alongside
        #: it. Reaped once its threads have actually ended.
        self._retired: List[ProcessingPipeline] = []
        self._receiver_failure_reported = False
        self.receiver_error = ""
        self.capture_error = ""
        #: A capture whose audio thread outlived its stop, for the same reason.
        self._lingering_capture: Optional[CaptureService] = None
        self._closed = False
        #: Set by close(): Quit is pending. Nothing new starts - no session,
        #: no saved-recording processing, no analysis - while accepted work
        #: and the final capture hand-off finish.
        self._closing = False
        self._close_in_progress = False
        #: Other users of the store that shutdown must wait for, by name: a
        #: digital analysis that will save its result, say. See activity().
        self._activities: Dict[str, int] = {}
        self._activity_lock = threading.Lock()
        #: Transmissions a capture saved that no processor accepted.
        self._unprocessed: List[str] = []
        #: The last step of shutdown - engines, then the store - runs off
        #: the caller's thread, once, with its outcome recorded. See close().
        self._final = _FinalCleanup(self._close_resources)
        self._store_closed = False
        #: Set when every user of the store has finished and only the final
        #: cleanup remains. The window shuts its own routes to the store
        #: before it asks for that cleanup to begin.
        self._ready_for_cleanup = False
        #: The end-of-run writes still in flight, oldest first.
        self._session_ends: List[_SessionEnd] = []
        #: Monitoring runs (session ids) the operator has stopped.
        self._stopped_runs: set = set()
        #: Serialises manual admission with a Stop's marker writes (see
        #: _SessionEnd.claims). Held only for one row's save and admission.
        self._row_claims = threading.Lock()
        # The named thread the operator is working in. One capture service and
        # one pipeline exist globally; this only decides which thread a run is
        # filed under and which rows the window shows.
        self._conversation_id: str = ""
        self._capture_conversation_id: str = ""
        #: The save path the starting run is pinned to (see start_session).
        self._capture_save_path: str = ""
        #: Portable transcripts for runs with a Session save path, written on
        #: a background thread of their own (babelfishr.portable).
        self.portable = PortableTranscripts(
            self.store, self.events, layout=lambda: self.config.recording.layout)
        #: Each Session's chosen save folder, kept in memory so readiness -
        #: which runs on a worker thread, possibly while the window is
        #: closing the store - never has to read the database for it.
        self._save_path_cache: Dict[str, str] = {}
        self._default_conversation_cache = ""
        #: The last preflight result per chosen folder: {chosen: (reason,
        #: time.time())}. Written by every probing call (readiness, choose,
        #: start, a probing save_path_info) and by the capture's fallback /
        #: restored reports; read by save_path_info(probe=False).
        self._preflight_results: Dict[str, tuple] = {}
        self._preflight_lock = threading.Lock()
        self.events.subscribe(self._on_save_path_event)
        try:
            for conversation_id, (chosen, is_default) in \
                    self.store.conversation_save_paths().items():
                self._save_path_cache[conversation_id] = chosen
                if is_default and not self._default_conversation_cache:
                    self._default_conversation_cache = conversation_id
        except Exception:  # noqa: BLE001 - filled in as Sessions are read
            log.debug("could not read Session save paths", exc_info=True)
        # Portable transcripts that could not be saved last time (a drive
        # unplugged): written now if their drive is back. On the writer
        # thread; nothing here touches the drive.
        self.portable.requeue_failed()

    # -- setup -----------------------------------------------------------
    def glossary_path(self) -> pathlib.Path:
        """The one location the glossary is read from and written to.

        Resolved by the configuration, so it lands under Application Support
        with everything else rather than in a legacy ~/.config directory the
        rest of the application does not know about.
        """
        return self.config.glossary_file()

    def _load_glossary(self) -> Glossary:
        path = self.glossary_path()
        return Glossary.load(str(path)) if path.exists() else Glossary()

    def save_glossary(self) -> str:
        return self.glossary.save(str(self.glossary_path()))

    @property
    def mode(self):
        return self.config.operating_mode()

    def mode_change_problem(self) -> str:
        """Why the mode cannot be changed right now, or "" when it can.

        Checked before anything is mutated, so a refusal leaves the
        configuration, the engines and the badge exactly as they were.
        """
        if self.session is not None:
            return ("Monitoring is running. Stop monitoring before changing "
                    "the processing mode - switching underneath a live "
                    "capture would leave the session recording with engines "
                    "chosen for a different mode.")
        pending = (self.standalone_pipeline.pending
                   if self.standalone_pipeline is not None else 0)
        if pending:
            return (f"{pending} saved recording(s) are still being processed. "
                    f"Wait for that to finish, then change the mode - the "
                    f"recordings are safe either way.")
        return self.shutdown_problem()

    # -- shutdown bookkeeping ----------------------------------------------
    def _reap(self) -> None:
        """Forget stopped processors and captures whose threads have ended."""
        self._retired = [p for p in self._retired if not p.finished]
        if (self.standalone_pipeline is not None
                and not self.standalone_pipeline.accepting
                and self.standalone_pipeline.finished):
            self.standalone_pipeline = None
            self._standalone_mode = None
        if (self._lingering_capture is not None
                and self._lingering_capture.settled):
            self._unprocessed.extend(self._lingering_capture.unprocessed)
            self._lingering_capture.unprocessed.clear()
            self._lingering_capture = None

    @property
    def closing(self) -> bool:
        """Quit is pending: accepted work finishes, nothing new starts."""
        return self._closing

    @contextlib.contextmanager
    def activity(self, name: str):
        """Register a user of the store that shutdown must wait for.

        The digital analysis runs on a worker thread and saves its result at
        the end; without this, close() could not see it and closed the
        database under it. Refused once Quit is pending, so that nothing
        new can begin using resources that are about to close.
        """
        with self._activity_lock:
            if self._closing:
                raise ProcessingBusy(
                    "BabelFishR is quitting; nothing new is started.")
            self._activities[name] = self._activities.get(name, 0) + 1
        try:
            yield
        finally:
            with self._activity_lock:
                self._activities[name] -= 1
                if self._activities[name] <= 0:
                    del self._activities[name]

    def active_operations(self) -> Dict[str, int]:
        with self._activity_lock:
            return dict(self._activities)

    def capture_finishing(self) -> bool:
        """A stopped capture has not settled: it may still hand over a job."""
        self._reap()
        return self._lingering_capture is not None

    def _track_retired(self, pipeline: ProcessingPipeline) -> None:
        if pipeline not in self._retired:
            self._retired.append(pipeline)

    def shutdown_problem(self) -> str:
        """Why nothing may start or change yet: a previous run is still leaving.

        A worker that outlived its stop timeout is not proof that its work
        finished, and a capture thread that has not returned still holds the
        detector. Until they have actually ended, the engines and the store
        they can reach stay open, the mode stays put, and monitoring or a new
        processor does not start beside them.
        """
        self._reap()
        stuck = [p for p in self._retired if p.pending]
        if self.standalone_pipeline is not None and self.standalone_pipeline.shutting_down:
            stuck.append(self.standalone_pipeline)
        if stuck:
            # A worker that has not returned *with work still accounted to
            # it* can still reach its engines. One that has finished its work
            # and is merely leaving cannot: it is tracked until it has gone
            # (close() waits for it), but it blocks nothing new.
            return ("A processor from the previous run is still shutting "
                    "down. Wait a moment, then try again - nothing is lost "
                    "either way.")
        if self._lingering_capture is not None:
            return ("The previous run has not released the audio input yet. "
                    "Wait a moment, then try again.")
        return ""

    def outstanding_work(self) -> int:
        """Unfinished jobs, plus anything that can still become one.

        Counts every processor's pending work, transmissions a capture saved
        that no processor accepted, and - as one - a stopped capture that has
        not settled, since its final flush may still produce a transmission.
        Zero therefore means nothing can still be waiting to be processed.
        """
        self._reap()
        total = len(self._unprocessed)
        for pipeline in (self.pipeline, self.standalone_pipeline, *self._retired):
            if pipeline is not None:
                total += pipeline.pending
        if self._lingering_capture is not None:
            total += 1 + len(self._lingering_capture.unprocessed)
        return total

    def _adopt_unprocessed(self) -> None:
        """Hand a processor whatever a capture saved but nothing accepted.

        Only reached with a settled capture. If no processor can be built
        (no engine in this mode) the ids stay recorded and are logged, never
        silently dropped and never reported as processed.
        """
        if not self._unprocessed:
            return
        pipeline = self._processing_pipeline(for_shutdown=True)
        if pipeline is None:
            log.warning("no processor for %d unprocessed transmission(s): %s",
                        len(self._unprocessed), ", ".join(self._unprocessed))
            return
        for tx_id in list(self._unprocessed):
            try:
                pipeline.submit(tx_id)
            except ProcessingStopped:
                break
            self._unprocessed.remove(tx_id)

    def _retire_processing(self) -> None:
        """Drop every engine and pipeline built under the outgoing mode.

        The idle check and the stop are one atomic step
        (:meth:`ProcessingPipeline.stop_if_idle`), so a job cannot slip in
        between them. Anything still accounted for, or a worker that has not
        returned, refuses the retirement - and with it the mode change - so
        the engines below are only ever closed when nothing can still call
        them.
        """
        if self.standalone_pipeline is not None:
            pipeline = self.standalone_pipeline
            if not pipeline.stop_if_idle(timeout=5.0):
                pending = pipeline.pending
                if pending:
                    raise ModeChangeRefused(
                        f"{pending} saved recording(s) are still being "
                        f"processed. Wait for that to finish, then change the "
                        f"mode - the recordings are safe either way.")
                # Idle and no longer accepting, but a worker has not returned.
                # It keeps its engines until it has; see shutdown_problem.
                raise ModeChangeRefused(
                    "A processor is still shutting down. Wait a moment, then "
                    "change the mode.")
            self.standalone_pipeline = None
        self._standalone_mode = None
        for engine in (self.transcription, self.translation):
            if engine is not None:
                try:
                    engine.close()
                except Exception:  # noqa: BLE001 - closing must not block a switch
                    log.debug("engine close failed during mode change",
                              exc_info=True)
        self.transcription = None
        self.translation = None

    def set_mode(self, mode, persist: bool = True,
                 timeout: Optional[float] = None) -> None:
        """Switch operating mode, persisting it so it survives a restart.

        An in-memory-only switch meant an operator who selected Field Offline
        was silently back in Online/Setup after relaunching - exactly the
        situation where a cloud engine could become selectable again.

        Two things happen in this order, and the order is the point. The
        refusal is checked first, so an unsafe switch changes nothing at all.
        Then every engine and pipeline built under the outgoing mode is
        retired *before* ``config.mode`` moves, so there is no instant at
        which a cloud-capable processor is reachable while the mode says
        Field Offline.

        A network-restricted target also waits (up to *timeout*, default
        ``mode_settle_timeout``) for running transfers to stop; if they do
        not, ModeChangeRefused is raised and nothing changed.
        """
        transition = self.request_mode(mode, persist=persist, timeout=timeout)
        if transition.wait() != ModeTransition.DONE:
            raise ModeChangeRefused(transition.message)

    @property
    def mode_transition(self) -> Optional[ModeTransition]:
        """The restricted-mode switch still waiting for transfers, if any."""
        return self._mode_transition

    def request_mode(self, mode, persist: bool = True,
                     timeout: Optional[float] = None) -> ModeTransition:
        """Start a mode change without blocking; see ModeTransition.

        The returned transition is already DONE when nothing had to settle.
        A newer request supersedes a pending one; asking for the mode that is
        already in force abandons it.
        """
        from .modes import OperatingMode

        target = OperatingMode(mode)
        timeout = self.mode_settle_timeout if timeout is None else timeout
        pending = self._mode_transition
        if target is self.mode:
            if pending is not None:
                pending.abandon(
                    f"{pending.target.title} was not turned on: "
                    f"{target.title} was chosen again before it took effect.")
            if persist and self.mode_save_error:
                self._save_mode()          # chosen again: try saving it again
            return ModeTransition(self, target, persist, 0.0,
                                  state=ModeTransition.DONE)

        problem = self.mode_change_problem()
        if problem:
            raise ModeChangeRefused(problem)

        if target.allows_downloads:
            if pending is not None:
                pending.abandon(f"{pending.target.title} was not turned on: "
                                f"{target.title} was chosen instead.")
            self._commit_mode(target, persist)
            return ModeTransition(self, target, persist, 0.0,
                                  state=ModeTransition.DONE)

        # Close the gate before letting go of an older request's, so it is
        # never open in between, and stop what is running.
        restriction = self.transfers.restrict(
            f"{target.title} was requested")
        if pending is not None:
            pending.abandon(f"{pending.target.title} was not turned on: "
                            f"{target.title} was chosen instead.")
        transition = ModeTransition(self, target, persist, timeout,
                                    restriction=restriction)
        self._mode_transition = transition
        transition.poll()
        return transition

    def _commit_mode(self, target, persist: bool) -> None:
        problem = self.mode_change_problem()
        if problem:
            raise ModeChangeRefused(problem)
        self._retire_processing()
        self.config.mode = target.value
        if persist:
            self._save_mode()

    def _save_mode(self) -> None:
        """Save the mode in force. A failure does not undo it - this session
        keeps the mode just chosen and its network policy - but is kept in
        ``mode_save_error`` (until a save succeeds) for the window to show,
        because the next launch reads the last saved settings."""
        try:
            self.config.save()
        except OSError as exc:  # noqa: BLE001 - never fatal
            log.warning("could not persist the operating mode: %s", exc)
            self.mode_save_error = str(exc) or type(exc).__name__
        else:
            self.mode_save_error = ""

    def whisper_model_directory(self, name: str) -> pathlib.Path:
        """Where this selection would load its weights, including a custom model."""
        from .providers.whisper_local import model_directory_for

        asr = self.config.asr
        if name == asr.model and asr.model_path:
            return pathlib.Path(asr.model_path).expanduser()
        return model_directory_for(self.config.paths().models, name)

    def can_change_whisper_model(self) -> bool:
        return (not self.closing and self.session is None
                and not self.outstanding_work() and not self.shutdown_problem())

    def set_whisper_model(self, name: str) -> None:
        """Select installed weights without changing a worker holding a recording."""
        from .providers.whisper_local import MODEL_SIZES, ModelState, inspect_model_directory

        asr = self.config.asr
        if name == asr.model:
            return
        if not self.can_change_whisper_model():
            raise ProcessingBusy("Stop monitoring and let queued recordings finish "
                                 "before switching the Whisper model.")
        if name not in MODEL_SIZES:
            raise ValueError(f"Unknown Whisper model: {name}")
        state, _ = inspect_model_directory(self.whisper_model_directory(name))
        if state is not ModelState.COMPLETE:
            raise ValueError(f"The {name} Whisper model is {state.value}. "
                             "Prepare it in Set up for field use first.")

        self._retire_processing()  # atomically closes admission to an idle processor
        previous = (asr.model, asr.model_path, self.config.setup.asr_model)
        # The operator has chosen a managed model. A custom path belonging
        # to the outgoing selection would otherwise silently override it.
        asr.model, asr.model_path, self.config.setup.asr_model = name, None, name
        try:
            self.config.save()
        except OSError:
            asr.model, asr.model_path, self.config.setup.asr_model = previous
            self.select_engines()
            raise

    def select_engines(self, strict: bool = False) -> EngineSummary:
        """Resolve the engines and report exactly what the operator is getting."""
        from .modes import OperatingMode

        summary = EngineSummary()
        summary.mode = self.mode

        if self.mode is OperatingMode.RECORD_ONLY:
            self.transcription = None
            self.translation = None
            summary.transcription = "disabled (Record Only)"
            summary.translation = "disabled (Record Only)"
            summary.warnings.append(
                "Record Only mode: transmissions are recorded and stored, but "
                "not transcribed or translated. Recordings can be processed "
                "later once a local model is prepared.")
            return summary

        try:
            self.transcription = build_transcription_engine(self.config)
            summary.transcription = self.transcription.name
            summary.transcription_placeholder = is_placeholder(self.transcription)
            if self.transcription.privacy.is_cloud:
                summary.privacy_notices.append(
                    f"Transcription: {self.transcription.privacy.describe()}")
        except EngineUnavailable as exc:
            self.transcription = None
            summary.warnings.append(f"Transcription unavailable: {exc}")
            if strict:
                raise

        try:
            self.translation = build_translation_engine(self.config)
            summary.translation = self.translation.name
            summary.translation_placeholder = is_placeholder(self.translation)
            if self.translation.privacy.is_cloud:
                summary.privacy_notices.append(
                    f"Translation: {self.translation.privacy.describe()}")
        except EngineUnavailable as exc:
            self.translation = None
            summary.warnings.append(f"Translation unavailable: {exc}")
            if strict:
                raise

        if summary.transcription_placeholder:
            summary.warnings.append(
                "Transcription is using the MOCK engine: the text produced is "
                "placeholder content, not a real transcription. Install the ASR "
                "extra for real transcription.")
        if summary.translation_placeholder:
            summary.warnings.append(
                "Translation is using the MOCK engine: the text produced is "
                "placeholder content, not a real translation.")
        return summary

    # -- profiles --------------------------------------------------------
    def profiles(self) -> List[RadioProfile]:
        return self.store.list_profiles()

    def save_profile(self, profile: RadioProfile) -> RadioProfile:
        return self.store.save_profile(profile)

    def use_profile(self, profile_id: Optional[str]) -> Optional[RadioProfile]:
        self.profile = self.store.get_profile(profile_id) if profile_id else None
        return self.profile

    # -- devices ---------------------------------------------------------
    def devices(self) -> List[AudioDevice]:
        return list_input_devices()

    def audio_backend_status(self) -> str:
        return backend_status()

    def selected_input_identity(self) -> DeviceIdentity:
        """The input the operator chose, as a stable identity."""
        return self.config.selected_input()

    def resolve_selected_input(self) -> Optional[DeviceMatch]:
        """Is the chosen input connected right now?

        ``None`` means it is not. It never means "here is a different device
        that happens to be available".
        """
        return resolve_identity(self.selected_input_identity())

    # -- a named receiver input (an extension's; none in BabelFishR) ---------
    @property
    def receiver(self):
        """The registered receiver controller, created on first use, or None.

        BabelFishR has no receiver. A separate product (KingFishR) supplies
        one through babelfishr.extensions from its own entry point.
        """
        if getattr(self, "_receiver", None) is None:
            from .extensions import first

            factory = first("receiver_controller")
            if factory is None:
                return None
            self._receiver = factory(self)
        return self._receiver

    def input_status(self) -> dict:
        """Everything the window needs to say what it is listening to.

        ``state`` is one of ``none`` (nothing chosen yet), ``system-default``
        (chosen deliberately), ``connected``, ``missing``, or ``ambiguous``.

        ``ambiguous`` is its own state rather than a flag on ``connected``,
        because a flag alongside a device is something a caller can forget to
        read, and the device is right there to be used.
        """
        selection = self.config.audio.input
        identity = self.selected_input_identity()
        if selection.kind == "receiver" and selection.confirmed:
            from .extensions import first

            receiver_status = first("receiver_status")
            if receiver_status is None:
                # A settings file from a version (or product) that had the
                # SDR receiver. Its receiver settings are kept as they are;
                # nothing is recorded until an audio input is chosen - not
                # the microphone, not the system default.
                return {"state": "receiver-unavailable", "identity": identity,
                        "device": None, "label": "", "expected": "",
                        "candidates": [], "message": RECEIVER_NOT_INCLUDED}
            status = receiver_status(self.config)
            label = status.get("label") or "receiver"
            return {"state": "receiver", "identity": identity, "device": None,
                    "label": label, "expected": label,
                    "candidates": [], "receiver": status}
        if selection.use_system_default and selection.confirmed:
            return {"state": "system-default", "identity": identity,
                    "device": None, "label": "macOS system default input",
                    "expected": "macOS system default input", "candidates": []}
        if not self.config.has_confirmed_input():
            return {"state": "none", "identity": identity, "device": None,
                    "label": "", "expected": "", "candidates": []}

        resolution = resolve_input(identity)
        expected = selection.label or identity.describe()
        if resolution.ambiguous:
            labels = unique_labels(list(resolution.candidates))
            return {"state": "ambiguous", "identity": identity, "device": None,
                    "label": expected, "expected": expected,
                    "candidates": [labels[device.index]
                                   for device in resolution.candidates]}
        if resolution.device is None:
            return {"state": "missing", "identity": identity, "device": None,
                    "label": expected, "expected": expected, "candidates": []}
        return {"state": "connected", "identity": identity,
                "device": resolution.device, "label": resolution.device.name,
                "expected": expected, "basis": resolution.basis,
                "candidates": []}

    # -- the microphone's start-capture level -----------------------------
    MIC_THRESHOLD_RANGE = (-80.0, -10.0)

    def microphone_route(self) -> str:
        """Is the chosen input the Mac's own microphone?

        ``"builtin"`` (chosen by name), ``"system-default-builtin"`` (the
        deliberately chosen system default, which macOS currently routes to
        the built-in microphone), ``"system-default-unconfirmed"`` (the
        deliberately chosen system default, when the hardware list cannot be
        read to say where it goes), or ``""`` - a USB interface, a receiver,
        nothing chosen. Never guessed from a fallback."""
        selection = self.config.audio.input
        if selection.kind == "receiver" or not selection.confirmed:
            return ""
        if selection.use_system_default:
            try:
                devices = list_input_devices()
            except Exception:  # noqa: BLE001 - no backend: cannot tell
                devices = []
            default = next((d for d in devices if d.is_default), None)
            if default is None:
                return "system-default-unconfirmed"
            return "system-default-builtin" if default.is_builtin else ""
        identity = self.selected_input_identity()
        if identity is not None and not identity.empty and identity.is_builtin:
            return "builtin"
        return ""

    def _mic_threshold_applies(self) -> bool:
        return (self.config.audio.mic_threshold_dbfs is not None
                and bool(self.microphone_route()))

    def capture_detector_settings(self, live: bool = True):
        """The gate for a capture: the detector's settings, with the
        microphone's own start-capture level when the input is the built-in
        microphone and the operator has set one (never for a replayed file)."""
        settings = self.config.detector.to_settings()
        if live and self._mic_threshold_applies():
            settings = dataclasses.replace(
                settings, mode="fixed",
                threshold_dbfs=float(self.config.audio.mic_threshold_dbfs)).validate()
        return settings

    def mic_gate_dbfs(self) -> Optional[float]:
        """The start-capture level the microphone uses now: its own setting,
        else the detector's fixed threshold; None while the detector follows
        the room (auto) and nothing has been set."""
        value = self.config.audio.mic_threshold_dbfs
        if value is not None:
            return float(value)
        if self.config.detector.mode == "fixed":
            return float(self.config.detector.threshold_dbfs)
        return None

    def set_mic_threshold(self, value: float) -> float:
        """Set the microphone's start-capture level (dBFS), save it, and -
        when monitoring the microphone - apply it to the running gate now."""
        low, high = self.MIC_THRESHOLD_RANGE
        value = round(max(low, min(high, float(value))), 1)
        self.config.audio.mic_threshold_dbfs = value
        try:
            self.config.save()
        except OSError:  # noqa: BLE001 - a preference is never worth a crash
            log.warning("could not save the microphone threshold")
        capture = self.capture
        if capture is not None and (capture.mic_gate or (
                not isinstance(capture.source, ReplayAudioSource)
                and bool(self.microphone_route()))):
            capture.mic_gate = True
            detector = capture.detector
            # One attribute swap: the capture thread reads the settings for
            # every frame and sees either the old gate or the new one.
            detector.settings = dataclasses.replace(
                detector.settings, mode="fixed", threshold_dbfs=value)
        return value

    def reset_mic_threshold(self) -> None:
        """Auto: drop the microphone's own start-capture level and go back to
        the detector profile (its mode - following the room, or its fixed
        threshold), saved; when monitoring the microphone, the running gate
        returns to that profile now. Other inputs never used the level."""
        self.config.audio.mic_threshold_dbfs = None
        try:
            self.config.save()
        except OSError:  # noqa: BLE001 - a preference is never worth a crash
            log.warning("could not save the microphone threshold")
        capture = self.capture
        if capture is not None and capture.mic_gate:
            profile = self.config.detector.to_settings()
            detector = capture.detector
            # The exact inverse of set_mic_threshold's swap: one attribute
            # assignment, so the capture thread sees the old gate or this one.
            # In automatic mode the room's floor kept being tracked meanwhile.
            detector.settings = dataclasses.replace(
                detector.settings, mode=profile.mode,
                threshold_dbfs=profile.threshold_dbfs)
            capture.mic_gate = False

    def replaying(self) -> bool:
        """Is the running capture a recorded file (Replay), not an input?"""
        capture = self.capture
        return capture is not None and isinstance(capture.source, ReplayAudioSource)

    def set_live_input_threshold(self, value: Optional[float]) -> None:
        """Adjust an external input's gate for this watch, or restore its profile."""
        capture = self.capture
        if capture is None or self.replaying() or capture.mic_gate:
            return
        profile = self.config.detector.to_settings()
        if value is None:
            capture.detector.settings = dataclasses.replace(
                capture.detector.settings, mode=profile.mode, threshold_dbfs=profile.threshold_dbfs)
        else:
            low, high = self.MIC_THRESHOLD_RANGE
            level = round(max(low, min(high, float(value))), 1)
            capture.detector.settings = dataclasses.replace(
                capture.detector.settings, mode="fixed", threshold_dbfs=level)

    # -- session ---------------------------------------------------------
    def start_session(self, source: Optional[AudioSource] = None, *,
                      device: Optional[str] = None,
                      replay_path: Optional[str] = None,
                      realtime_replay: bool = False,
                      name: str = "", profile_id: Optional[str] = None,
                      target_language: Optional[str] = None,
                      source_language: Optional[str] = None,
                      source_language_mode: Optional[str] = None,
                      identity: Optional[DeviceIdentity] = None,
                      workers: int = 1) -> Session:
        """Open a session and begin capturing."""
        if self.capture is not None:
            raise RuntimeError("a session is already running")

        # Before anything is written - and before any source is opened: a
        # pending Quit, a previous run still shutting down, or a busy
        # standalone processor refuses the start outright rather than being
        # waited on or started alongside. Building the receiver's source
        # launches processes and tunes a radio; none of that may begin while
        # the application is closing.
        if self._closing:
            raise ProcessingBusy("BabelFishR is quitting; monitoring cannot "
                                 "start now.")
        problem = self.shutdown_problem()
        if problem:
            raise ProcessingBusy(problem)
        # The selected Session's own save destination, checked now and
        # pinned to this run. Unavailable refuses the start with the reason:
        # never a silent switch to the local folder before a watch begins.
        save_path = self._preflight_for_start(self.conversation_id)
        self._discard_standalone_pipeline()

        if source is None:
            source = self._build_source(device, replay_path, realtime_replay,
                                        identity)

        if self.transcription is None and self.translation is None:
            self.select_engines()

        # The thread selected right now is this run's destination, and it is
        # captured here rather than read later: switching tabs mid-watch must
        # not move traffic that is already arriving.
        self._capture_conversation_id = self.conversation_id
        self._capture_save_path = save_path
        try:
            return self._open_session(
                source, device, name, profile_id, target_language,
                source_language, source_language_mode, workers)
        except Exception as exc:
            self._abandon_failed_start(exc)
            raise

    def _abandon_failed_start(self, exc: BaseException) -> None:
        """Undo a start that did not finish, without hiding why it failed.

        Every step here is in a guard of its own - genuinely its own, one
        try block per operation. A cleanup that raises would
        replace the operator's real error - "the interface is not connected" -
        with whatever went wrong while tidying up, which is the less useful of
        the two and not the one they can act on.

        The row is the subtle part. ``_open_session`` writes the Session
        before it starts the workers, so a failure after that point leaves a
        run in the database with ``ended_at`` NULL, and by then ``self.session``
        has been cleared - so the caller's later ``stop_session()`` has nothing
        to close it with, and it stays open forever. A monitoring run that
        never began must not read as one still in progress.
        """
        session = self.session
        self._capture_conversation_id = ""
        self._capture_save_path = ""
        self._session_mode = None
        self.session = None
        self.capture = None

        if self.pipeline is not None:
            pipeline, self.pipeline = self.pipeline, None
            try:
                # Workers may already be running: stop them rather than leave
                # threads behind on a session that does not exist. One that
                # does not return in time is kept in view, not forgotten.
                if not pipeline.stop(wait=True, timeout=5.0):
                    self._track_retired(pipeline)
            except Exception:  # noqa: BLE001 - never mask the real failure
                log.debug("failed-start pipeline cleanup failed", exc_info=True)

        if session is None:
            return

        # Closed, not deleted. An implementation choice, not a stated
        # requirement: the row records that a start was attempted and failed,
        # which is worth keeping, and deleting rows on an error path is how
        # audit history and - if the model ever changes - real data get lost.
        # It holds no transmissions, so it is invisible in the thread.
        #
        # Two independent operations, closing first. An earlier version put
        # both in one try block and claimed they were independently guarded:
        # they were not, so a failure writing the explanatory note skipped
        # close_session() entirely and left the run open with nothing able to
        # close it. The note is a nicety; the open row is the defect.
        session.ended_at = utcnow()
        try:
            self.store.close_session(session.id, ended_at=session.ended_at)
        except Exception:  # noqa: BLE001 - never mask the real failure
            log.debug("failed-start close_session failed", exc_info=True)

        try:
            session.notes = (
                f"Monitoring failed to start: "
                f"{type(exc).__name__}: {exc}".strip())[:500]
            # save_session writes ended_at too, so this is also the fallback
            # if close_session above did not get through.
            self.store.save_session(session)
        except Exception:  # noqa: BLE001 - never mask the real failure
            log.debug("failed-start note could not be saved", exc_info=True)

    def _open_session(self, source, device, name, profile_id, target_language,
                      source_language, source_language_mode,
                      workers: int) -> Session:
        """The rest of the start, after the destination has been pinned."""
        profile_id = profile_id or self.config.session.profile_id
        profile = self.use_profile(profile_id)

        mode = source_language_mode or self.config.session.source_language_mode
        session = Session(
            name=name,
            audio_device=getattr(source, "name", "unknown"),
            audio_device_id=str(device) if device is not None else None,
            sample_rate=source.sample_rate,
            profile_id=profile.id if profile else None,
            profile_label=profile.label() if profile else "",
            source_language_mode=SourceLanguageMode(mode),
            source_language=(source_language or self.config.session.source_language
                             or (profile.default_source_language if profile else None)),
            target_language=target_language or self.config.translate.target_language,
            transcription_engine=self.transcription.name if self.transcription else "",
            translation_engine=self.translation.name if self.translation else "",
            conversation_id=self._capture_conversation_id,
            save_path=self._capture_save_path,
        )
        self.store.save_session(session)
        self.session = session
        if session.save_path:
            self.portable.track_run(session.id)

        reuse = self.standalone_pipeline
        if reuse is not None and self._can_reuse(reuse, busy=False):
            # Same worker, engines and mode as before (see
            # _discard_standalone_pipeline); only the run is new.
            self.standalone_pipeline, self._standalone_mode = None, None
            reuse._session = session
            self.pipeline = reuse
        else:
            self.pipeline = ProcessingPipeline(
                store=self.store, transcription=self.transcription,
                translation=self.translation, config=self.config,
                events=self.events, glossary=self.glossary, workers=workers)
            self.pipeline.start(session)
        self._session_mode = self.mode

        live = not isinstance(source, ReplayAudioSource)
        self.capture = CaptureService(
            source=source, store=self.store, session=session, config=self.config,
            events=self.events, pipeline=self.pipeline, profile=profile,
            detector_settings=self.capture_detector_settings(live=live))
        self.capture.mic_gate = live and self._mic_threshold_applies()
        self.events.publish("session", session)
        return session

    def _build_source(self, device: Optional[str], replay_path: Optional[str],
                      realtime: bool,
                      identity: Optional[DeviceIdentity] = None) -> AudioSource:
        if replay_path:
            return ReplayAudioSource(replay_path, realtime=realtime,
                                     block_size=self.config.audio.block_size)

        selection = self.config.audio.input
        if self.config.input_is_receiver and device is None:
            # The operator chose the receiver by name. Everything up to a
            # source comes from the receiver controller, and a receiver that
            # cannot be used is an error - never another input in its place.
            receiver = self.receiver
            if receiver is None:
                raise InputNotSelected(RECEIVER_NOT_INCLUDED)
            source = receiver.open_source()
            self._signal_source = source
            return source

        if identity is None or identity.empty:
            if device is not None:
                # An explicit selector from this call or the command line: the
                # operator is naming a device now and can see the result.
                identity = None
            elif selection.use_system_default and selection.confirmed:
                # A deliberate, visibly labelled choice. Not a fallback.
                identity = None
            elif selection.identity:
                identity = self.config.selected_input()
            else:
                raise InputNotSelected(
                    "No audio input has been chosen. Choose the input you want "
                    "to monitor - the built-in microphone for a bench test, or "
                    "your radio interface - before starting. BabelFishR will "
                    "not pick one for you.")

        if identity is not None and not identity.empty:
            # Resolve before a Session row and a pipeline exist. LiveAudioSource
            # would refuse on start() anyway, but by then a session has been
            # opened and has to be unwound; and "monitoring never began" is a
            # clearer thing to tell an operator than "monitoring stopped".
            resolution = resolve_input(identity)
            if resolution.ambiguous:
                raise AmbiguousInputDevice(identity, resolution.candidates)
            if resolution.device is None:
                raise InputDeviceMissing(identity)

        return LiveAudioSource(
            device=device if device is not None else self.config.audio.device,
            identity=identity,
            sample_rate=self.config.audio.sample_rate,
            block_size=self.config.audio.block_size,
            channels=self.config.audio.channels,
            reconnect=self.config.audio.reconnect,
            on_status=lambda kind, message: self.events.publish(
                "audio-status", {"kind": kind, "message": message}),
        )

    def begin_capture(self) -> None:
        """Start the capture thread (asynchronous)."""
        if self.capture is None:
            raise RuntimeError("no session started")
        self.capture.start()

    def run_replay(self, timeout: Optional[float] = None) -> int:
        """Run a replay session synchronously, then wait for processing."""
        if self.capture is None:
            raise RuntimeError("no session started")
        captured = self.capture.run_to_completion(timeout=timeout)
        self.wait_for_processing()
        return captured

    def wait_for_processing(self, timeout: float = 120.0) -> bool:
        """Block until queued *and in-flight* work is finished.

        Waiting on queue depth alone would return while a worker was still
        inside a slow transcription, so this delegates to the pipeline's own
        in-flight accounting.
        """
        if self.pipeline is None:
            return True
        return self.pipeline.wait_until_idle(timeout=timeout)

    def _discard_standalone_pipeline(self) -> None:
        """Retire an idle standalone pipeline, or refuse immediately.

        The first version waited up to thirty seconds for in-flight work,
        which froze the window when the operator pressed Start Monitoring
        while a saved recording was being transcribed. Waiting is not this
        method's decision to make: it either retires an idle processor at
        once, or refuses and says why.
        """
        self._reap()
        if self.standalone_pipeline is None:
            return
        pipeline = self.standalone_pipeline
        if self._can_reuse(pipeline):
            # Still finishing an engine call abandoned at Stop, or manual
            # work: the new run queues behind it on the same worker rather
            # than being refused or running a second set of engines beside
            # it. Kept as is for _open_session to adopt.
            return
        if not pipeline.stop_if_idle(timeout=5.0):
            pending = pipeline.pending
            if pending:
                raise ProcessingBusy(
                    f"{pending} saved recording(s) are still being transcribed. "
                    f"Wait for that to finish, then start monitoring - nothing "
                    f"is lost either way.")
            raise ProcessingBusy(
                "The previous processor is still shutting down. Wait a "
                "moment, then start monitoring.")
        self.standalone_pipeline = None
        self._standalone_mode = None

    def _can_reuse(self, pipeline: ProcessingPipeline, busy: bool = True) -> bool:
        """A leftover processor may serve the next run only when it is still
        accepting, holds no manual job, and owns exactly this mode's current
        engines (with ``busy``, only when it still has work - an idle one is
        retired)."""
        # Only for engine calls abandoned at Stop: a processor running a
        # manual saved-recording job still refuses the start, as before.
        return (pipeline.accepting and (pipeline.pending > 0 or not busy)
                and not pipeline.has_manual_work
                and self._standalone_mode is self.mode
                and pipeline.transcription is self.transcription
                and pipeline.translation is self.translation)

    def stop_session(self) -> Optional[Session]:
        """Stop capture and forget where it was going.

        The destination is pinned for the life of a run so switching tabs
        cannot redirect live traffic. When the run ends there is no live
        traffic, and leaving it set made the window keep announcing
        "Recording into ..." after monitoring had stopped.
        """
        session = self.session
        # The operator's choice (2026-11-25): Stop cuts the input off at once
        # (the capture's audio cutoff, below) and finishes everything accepted
        # up to that cutoff - the running job, the queued ones and the final
        # flush of a message still open - posting each result in its own
        # session. Nothing here waits.
        stopped_ids: List[str] = []
        if self.capture is not None:
            capture, self.capture = self.capture, None
            # Nothing here waits on audio. The join, the source close and the
            # final flush run on the capture's own stopper thread (or at once,
            # when the audio thread has already returned). Until it has
            # settled the capture stays in view as a producer that can still
            # hand over its last transmission; the processor below stays
            # accepting for exactly that reason.
            capture.stop_async()
            if capture.settled:
                self._unprocessed.extend(capture.unprocessed)
                capture.unprocessed.clear()
            else:
                self._lingering_capture = capture
        if getattr(self, "_receiver", None) is not None:
            # Our consumers of the receiver (the stream, dsd-neo) go with the
            # run - stopped and waited for by the capture's stopper thread,
            # like any source. SDR++ itself stays as the operator left it.
            self._receiver.release_source()
            self._signal_source = None
        if self.pipeline is not None:
            pipeline, self.pipeline = self.pipeline, None
            # Nothing is waited for on the caller's thread - this runs on the
            # window's - and nothing accepted is abandoned. An idle processor
            # stops at once; one with work still outstanding, or one a
            # lingering capture may still hand a final transmission to,
            # carries on as the standalone processor: still accounted for by
            # every check, still where Retry and Transcribe anyway go, and
            # stopped only once it is idle. The 30-second wait this replaces
            # froze the window and, when it ran out, forgot the worker.
            if (self._lingering_capture is None
                    and pipeline.stop_if_idle(wait=False)):
                # Idle: admission is closed and the workers have been told to
                # leave. Nothing is joined here - an earlier version joined
                # for up to 5 s on this thread. The worker ends on its own;
                # it stays tracked until it has, and close() waits for it.
                if not pipeline.finished:
                    self._track_retired(pipeline)
            else:
                self.standalone_pipeline = pipeline
                self._standalone_mode = self._session_mode
        self._session_mode = None
        self._capture_conversation_id = ""
        self._capture_save_path = ""
        if session is not None:
            # The end is recorded off this thread. The write takes the store
            # lock, which a worker saving a transcript may be holding; an
            # earlier version waited for it here, on the window's thread.
            # Identity and time are fixed now; the write is tracked until
            # it lands, and close() waits for it before the store closes.
            session.ended_at = utcnow()
            end = _SessionEnd(self.store, session.id, session.ended_at,
                              stopped_ids=stopped_ids, events=self.events,
                              in_flight=self._held_by_a_processor,
                              claims=self._row_claims)
            self._session_ends.append(end)
            end.start()
            self.events.publish("session", session)
        self.session = None
        return session

    # -- the end-of-run write --------------------------------------------
    def _held_by_a_processor(self, tx_id: str) -> bool:
        return any(p is not None and p.is_in_flight(tx_id)
                   for p in (self.pipeline, self.standalone_pipeline, *self._retired))

    def is_manually_processing(self, tx_id: str) -> bool:
        """A manual job (Retry, Transcribe anyway) holds this recording."""
        return any(p is not None and p.is_manual(tx_id)
                   for p in (self.pipeline, self.standalone_pipeline))

    def run_stopped(self, run: Optional[str]) -> bool:
        """This monitoring run was stopped: its automatic results are not
        shown (the window drops its events)."""
        return run is not None and run in self._stopped_runs

    def _reap_session_ends(self) -> None:
        self._session_ends = [e for e in self._session_ends if not e.done]

    def session_end_pending(self) -> bool:
        """An end-of-run write has not landed yet (or failed and awaits retry)."""
        self._reap_session_ends()
        return bool(self._session_ends)

    @property
    def persistence_error(self) -> str:
        """Why the last end-of-run write failed, or "" - it will be retried."""
        for end in self._session_ends:
            if end.error is not None:
                return f"{type(end.error).__name__}: {end.error}"
        return ""

    def wait_for_session_ends(self, timeout: Optional[float] = None) -> bool:
        """Block until every end-of-run write has landed. For blocking callers."""
        from time import monotonic

        deadline = None if timeout is None else monotonic() + timeout
        for end in list(self._session_ends):
            left = None if deadline is None else max(0.0, deadline - monotonic())
            end.join(left)
        self._reap_session_ends()
        return not self._session_ends

    def resume_pending(self) -> int:
        return self.pipeline.resume_pending() if self.pipeline else 0

    # -- processing recordings that are already on disk -------------------
    def processing_problem(self, tx_id: str) -> str:
        """Why a saved recording cannot be processed, or "" when it can.

        A precise sentence naming the real obstacle. It is never "start
        monitoring first": a WAV on disk does not need a microphone.
        """
        from .modes import OperatingMode

        tx = self.store.get_transmission(tx_id)
        if tx is None:
            return "That transmission is no longer in the database."
        if not tx.audio_path:
            return "No audio file was recorded for this transmission."
        if not pathlib.Path(tx.audio_path).exists():
            return (f"The recording file is missing:\n{tx.audio_path}\n\n"
                    f"It may have been moved or deleted outside BabelFishR.")
        if self.mode is OperatingMode.RECORD_ONLY:
            return ("Record Only mode has transcription switched off. Change "
                    "the operating mode, then try again - the recording is "
                    "kept either way.")
        if self._closing:
            return "BabelFishR is quitting; nothing new is started."
        problem = self.shutdown_problem()
        if problem:
            return problem
        if (self.pipeline is not None
                and self._session_mode is not self.mode):
            return ("Monitoring is running with engines chosen for a "
                    "different operating mode. Stop monitoring, then try "
                    "again.")
        pipeline = self._processing_pipeline()
        if pipeline is None:
            summary = self.select_engines()
            detail = "; ".join(summary.warnings) or "no transcription engine"
            return (f"No transcription engine is available in "
                    f"{self.mode.label}: {detail}")
        if pipeline.is_in_flight(tx_id):
            return ("This message is still being processed. Try again when it "
                    "has finished.")
        return ""

    def _processing_pipeline(self, for_shutdown: bool = False
                             ) -> Optional[ProcessingPipeline]:
        """The live pipeline when monitoring, otherwise a standalone one.

        ``for_shutdown`` is close()'s own route in: once Quit is pending no
        new saved-recording work is taken from anyone else, but a
        transmission the capture saved on its way out still gets a processor.

        Deliberately not a fake capture session: no Session row is created, no
        audio device is opened, and nothing about the operator's monitoring
        state changes. It publishes on the same event bus, so a bubble updates
        exactly as it does during a live session, and it runs on its own
        worker thread so the window never freezes.
        """
        self._reap()
        if self._closing and not for_shutdown:
            return None
        if self.pipeline is not None:
            # A live pipeline cannot outlive its mode through set_mode, which
            # refuses while monitoring. This covers the other route in: a
            # direct write to config.mode. Nothing is processed rather than
            # processed by engines the current mode forbids.
            return self.pipeline if self._session_mode is self.mode else None
        if self.standalone_pipeline is not None:
            if self.standalone_pipeline.shutting_down:
                return None            # retiring: takes nothing new
            if self._standalone_mode is self.mode:
                return self.standalone_pipeline
            # Defence in depth. set_mode retires this already; reaching here
            # means the mode moved some other way, and the cached processor
            # belongs to the old one.
            if self.standalone_pipeline.pending:
                return None
            try:
                self._retire_processing()
            except ModeChangeRefused:
                return None
        if any(p.pending for p in self._retired):
            return None                # nothing new starts beside a straggler

        self.select_engines()          # honours the current operating mode
        if self.transcription is None:
            return None
        pipeline = ProcessingPipeline(
            store=self.store, transcription=self.transcription,
            translation=self.translation, config=self.config,
            events=self.events, glossary=self.glossary)
        pipeline.start(None)
        self.standalone_pipeline = pipeline
        self._standalone_mode = self.mode
        return pipeline

    # -- data ------------------------------------------------------------
    def transmissions(self, session_id: Optional[str] = None,
                      limit: int = 500) -> List[Transmission]:
        target = session_id or (self.session.id if self.session else None)
        return self.store.list_transmissions(session_id=target, limit=limit)

    # -- named Session threads (Conversations) ---------------------------
    def conversations(self, include_hidden: bool = False):
        return self.store.list_conversations(include_hidden=include_hidden)

    @property
    def conversation_id(self) -> str:
        """The thread the operator is viewing. Defaults to General."""
        if not self._conversation_id:
            self._conversation_id = self.store.default_conversation().id
        return self._conversation_id

    def select_conversation(self, conversation_id: str) -> str:
        """Change the *viewed* thread.

        Deliberately does not touch capture. An operator reviewing an older
        thread while a watch is running must not have their incoming traffic
        silently refiled - the destination was fixed when monitoring started.
        """
        if self.store.get_conversation(conversation_id) is not None:
            self._conversation_id = conversation_id
            self.config.session.conversation_id = conversation_id
        return self.conversation_id

    def create_conversation(self, name: str):
        conversation = self.store.create_conversation(name)
        return conversation

    def rename_conversation(self, conversation_id: str, name: str):
        return self.store.rename_conversation(conversation_id, name)

    def set_conversation_color(self, conversation_id: str, color: str):
        """Colour one Session's tab. "" restores the default."""
        return self.store.set_conversation_color(conversation_id, color)

    # -- a Session's save path ---------------------------------------------
    def _chosen_save_path(self, conversation_id: str) -> str:
        conversation = self.store.get_conversation(conversation_id)
        chosen = conversation.save_path if conversation is not None else ""
        self._save_path_cache[conversation_id] = chosen
        return chosen

    def _standard_dir(self) -> pathlib.Path:
        return self.config.recordings_path()

    def _probe_save_path(self, chosen: str) -> str:
        """Preflight *chosen* now, remember the result, and on success queue
        its unsaved portable transcripts again (on the writer thread)."""
        from . import savepath

        reason = savepath.preflight(chosen)
        self._record_preflight(chosen, reason)
        return reason

    def _record_preflight(self, chosen: str, reason: str) -> None:
        import time

        if not chosen:
            return
        with self._preflight_lock:
            self._preflight_results[chosen] = (reason, time.time())
        if not reason:
            self.portable.requeue_failed(chosen)

    def _on_save_path_event(self, event) -> None:
        """The capture's own reports update the last known state too."""
        if event.kind != "save-path":
            return
        payload = event.payload or {}
        state, chosen = payload.get("state"), payload.get("chosen", "")
        if not chosen:
            return
        if state == "fallback":
            import time

            with self._preflight_lock:
                self._preflight_results[chosen] = (payload.get("reason", ""), time.time())
        elif state == "restored":
            import time

            with self._preflight_lock:
                self._preflight_results[chosen] = ("", time.time())

    def save_path_info(self, conversation_id: Optional[str] = None, *,
                       probe: bool = True) -> SavePathInfo:
        """Where this Session's new recordings go, and whether that works.

        *conversation_id* defaults to the Session being viewed. Returns a
        :class:`~babelfishr.savepath.SavePathInfo`:

        * ``chosen`` - the stored folder ("" = standard destination);
        * ``owned_dir`` - ``<chosen>/BabelFishR`` (None when standard);
        * ``effective_dir`` - the folder new recordings go into:
          ``<chosen>/BabelFishR/recordings`` when available, otherwise the
          standard folder (where a running watch falls back to - a new watch
          refuses to start instead);
        * ``standard_dir`` - ``config.recording.directory``;
        * ``state`` - "standard", "ok" or "unavailable"; ``reason`` - why
          (e.g. "not found (drive ejected or folder removed)", "read-only");
        * ``is_custom``.

        With ``probe=True`` (the default) this runs the same preflight as
        choosing it - uniquely named temporary files written, synced and
        removed in the BabelFishR folder and its data folders - and records
        the result. That touches the drive: keep it off the window's
        render path. ``probe=False`` does no I/O on the destination at all
        (and no database read once the Session's choice is known - it is
        never blocked by the store's lock) and returns the last
        recorded result - from readiness, set_save_path, start_session, a
        probing call, or the capture's fallback/restored report - with
        ``checked_at`` set; a custom path never checked in this run of the
        application reads ``state="unchecked"``, ``reason=""``, and its
        intended ``effective_dir`` (``<chosen>/BabelFishR/recordings``).
        """
        from . import savepath

        conversation_id = conversation_id or self.conversation_id
        if not probe and conversation_id in self._save_path_cache:
            # The window's path (Stop, redraws): never wait on the store's
            # lock, which a long write elsewhere may hold. The choice is
            # kept current by launch, set_save_path and every store read.
            chosen = self._save_path_cache[conversation_id]
        else:
            chosen = self._chosen_save_path(conversation_id)
        standard = self._standard_dir()
        if not chosen:
            return SavePathInfo(chosen="", owned_dir=None, effective_dir=standard,
                                standard_dir=standard, state="standard")
        if probe:
            self._probe_save_path(chosen)
        with self._preflight_lock:
            known = self._preflight_results.get(chosen)
        if known is None:
            return SavePathInfo(chosen=chosen, owned_dir=savepath.owned_dir(chosen),
                                effective_dir=savepath.recordings_dir(chosen),
                                standard_dir=standard, state="unchecked")
        reason, checked_at = known
        if not reason:
            return SavePathInfo(chosen=chosen, owned_dir=savepath.owned_dir(chosen),
                                effective_dir=savepath.recordings_dir(chosen),
                                standard_dir=standard, state="ok",
                                checked_at=checked_at)
        return SavePathInfo(chosen=chosen, owned_dir=savepath.owned_dir(chosen),
                            effective_dir=standard, standard_dir=standard,
                            state="unavailable", reason=reason,
                            checked_at=checked_at)

    def save_path_locked(self, conversation_id: str) -> bool:
        """Monitoring is recording into this Session: its destination is
        fixed until Stop."""
        return self.capture is not None and self._capture_conversation_id == conversation_id

    def set_save_path(self, conversation_id: str,
                      folder: Optional[str]) -> SavePathInfo:
        """Point a Session at *folder*, or back at the standard destination.

        *folder* None or "" restores the standard destination, which is
        always allowed (except while the Session records). Otherwise the
        folder must be a complete path to an existing, writable folder: it
        is preflighted (the BabelFishR folder is created beneath it and a
        temporary file written and removed there) and stored only if that
        works. Raises :class:`SavePathError` - and saves nothing - when the
        folder fails its preflight, when the Session does not exist, or
        while monitoring is recording into this Session.

        Only new monitoring runs use the new destination. Recordings already
        made stay where they are and keep playing from there; a run already
        started keeps the destination it started with.
        """
        from . import savepath

        if self.store.get_conversation(conversation_id) is None:
            raise SavePathError("That Session no longer exists.")
        if self.save_path_locked(conversation_id):
            raise SavePathError(
                "Monitoring is recording into this Session. Its save path "
                "cannot change until you stop monitoring.")
        chosen = ""
        if folder is not None and str(folder).strip():
            chosen = savepath.normalise(str(folder))
            if not chosen:
                raise SavePathError(
                    f"Save path {folder}: {savepath.NOT_ABSOLUTE}")
            reason = self._probe_save_path(chosen)
            if reason:
                raise SavePathError(savepath.describe(chosen, reason))
        self.store.set_conversation_save_path(conversation_id, chosen)
        self._save_path_cache[conversation_id] = chosen
        info = self.save_path_info(conversation_id, probe=False)
        self.events.publish("save-path", {
            "state": "changed", "conversation_id": conversation_id,
            "chosen": chosen, "path": str(info.effective_dir), "reason": "",
            "message": (f"New recordings for this Session go to "
                        f"{info.effective_dir}.")})
        return info

    def default_export_dir(self, conversation_id: Optional[str] = None) -> pathlib.Path:
        """Where an export of this Session should be offered by default.

        ``<chosen>/BabelFishR/exports`` (created) when the Session has a save
        path that is available; otherwise the standard default - the
        Documents folder when there is one, else the home folder.
        """
        from . import savepath

        conversation_id = conversation_id or self.conversation_id
        chosen = self._chosen_save_path(conversation_id)
        if chosen and not self._probe_save_path(chosen):
            try:
                return savepath.ensure_subdir(chosen, savepath.EXPORTS_DIRNAME)
            except OSError:
                log.warning("could not create the exports folder under %s", chosen)
        home = pathlib.Path.home()
        documents = home / "Documents"
        return documents if documents.is_dir() else home

    def _preflight_for_start(self, conversation_id: str) -> str:
        """The save path a new run in this Session will use; raises
        SavePathError with the concrete reason when it is unavailable."""
        from . import savepath

        chosen = self._chosen_save_path(conversation_id)
        if chosen:
            reason = self._probe_save_path(chosen)
            if reason:
                raise SavePathError(
                    savepath.describe(chosen, reason) + ". Monitoring did not "
                    "start. Reconnect the drive, or choose another save path "
                    "(or the standard location) for this Session.")
        return chosen

    def portable_transcript_problem(self, tx_id: str) -> str:
        """Why this message's portable transcript is not saved, or ""."""
        failure = self.portable.failures.get(tx_id)
        if failure is None:
            tx = self.store.get_transmission(tx_id)
            failure = (tx.signal_metadata or {}).get("portable_transcript") if tx else None
        if not failure:
            return ""
        return (f"The portable transcript could not be saved to "
                f"{failure.get('path', '')} ({failure.get('reason', '')}).")

    def wait_for_portable_transcripts(self, timeout: Optional[float] = 10.0) -> bool:
        """Block until every requested portable transcript write has been
        attempted. For blocking callers and tests."""
        return self.portable.wait_idle(timeout=timeout)

    def _sidecar_targets(self, rows) -> Dict[str, tuple]:
        """{tx id: (portable transcript path, chosen)} for rows of runs with
        a save path, worked out before a deletion takes the rows away."""
        targets: Dict[str, tuple] = {}
        sessions: Dict[str, Any] = {}
        for tx in rows:
            if tx is None:
                continue
            if tx.session_id not in sessions:
                sessions[tx.session_id] = self.store.get_session(tx.session_id)
            session = sessions[tx.session_id]
            if session is None or not session.save_path:
                continue
            targets[tx.id] = (sidecar_path(session.save_path, tx, session,
                                           self.config.recording.layout),
                              session.save_path)
        return targets

    def _settle_sidecars(self, targets: Dict[str, tuple]) -> None:
        """After a deletion or history clear: remove the portable transcript
        of each message that is gone, rewrite the rest (off this thread)."""
        for tx_id, (path, chosen) in targets.items():
            if self.store.get_transmission(tx_id) is None:
                self.portable.remove(path, chosen)
            else:
                self.portable.request(tx_id)

    # -- removing messages -------------------------------------------------
    def owned_roots(self) -> List[str]:
        """Directories whose files BabelFishR created and may delete.

        The Recordings folder, and the BabelFishR folder beneath each save
        path a Session has or a run was started with (``<chosen>/BabelFishR``)
        - never the chosen folder itself or anything else in it. A WAV the
        operator replayed from their own folder, an export, a backup, a
        shared copy - none of those are ours. A BabelFishR folder that has
        been replaced by a link is not trusted.
        """
        from . import savepath

        roots = [str(pathlib.Path(self.config.recording.directory).expanduser())]
        try:
            chosen_folders = self.store.save_path_roots()
        except Exception:  # noqa: BLE001 - the standard root still applies
            log.debug("could not read save paths", exc_info=True)
            chosen_folders = []
        for chosen in chosen_folders:
            owned = savepath.owned_dir(chosen)
            if owned.is_symlink():
                continue
            if str(owned) not in roots:
                roots.append(str(owned))
        return roots

    def removal_problem(self, tx_id: str) -> str:
        """Why this message cannot be removed right now, or "" when it can."""
        tx = self.store.get_transmission(tx_id)
        if tx is None:
            return "That message is no longer in the database."
        for pipeline in (self.pipeline, self.standalone_pipeline):
            if pipeline is not None and pipeline.is_in_flight(tx_id):
                return ("This message is still being processed. Wait for the "
                        "transcript to finish, then try again.")
        return ""

    def remove_from_thread(self, tx_id: str):
        """Take a message out of view; keep its data. Restorable."""
        return self.store.hide_transmission(tx_id, hidden=True)

    def restore_to_thread(self, tx_id: str):
        return self.store.hide_transmission(tx_id, hidden=False)

    def deletion_inventory(self, tx_id: str):
        tx = self.store.get_transmission(tx_id)
        return None if tx is None else self.store.deletion_inventory(
            tx, self.owned_roots())

    def delete_permanently(self, tx_id: str):
        """Delete the message and the files that are its alone.

        Playback of it is the window's to stop first; processing is refused
        via removal_problem(). Returns the report, or None if already gone.
        """
        targets = self._sidecar_targets([self.store.get_transmission(tx_id)])
        report = self.store.delete_transmission_permanently(tx_id, self.owned_roots())
        self._settle_sidecars(targets)
        return report

    def leftover_deletions(self):
        return self.store.leftover_deletions()

    # -- removing whole Sessions ---------------------------------------------
    GENERAL_REMOVAL_PENDING = (
        "General is the default Session and its tab is always kept. To empty "
        "it, use Clear Session History\u2026 instead.")

    def conversation_removal_problem(self, conversation_id: str) -> str:
        """Why this Session cannot be removed right now, or "" when it can."""
        conversation = self.store.get_conversation(conversation_id)
        if conversation is None:
            return "That Session no longer exists."
        if conversation.is_default:
            return self.GENERAL_REMOVAL_PENDING
        if self.capture is not None and self._capture_conversation_id == conversation_id:
            return ("Monitoring is recording into this Session. Stop monitoring "
                    "first, then remove it.")
        for session_id in self.store.session_ids_for_conversation(conversation_id):
            for tx in self.store.list_transmissions(session_id=session_id,
                                                    limit=1_000_000,
                                                    include_hidden=True):
                if self.removal_problem(tx.id).startswith("This message is still"):
                    return ("A message in this Session is still being processed. "
                            "Wait for it to finish, then try again.")
        return ""

    def hide_conversation(self, conversation_id: str):
        hidden = self.store.hide_conversation(conversation_id, hidden=True)
        if hidden is not None and self._conversation_id == conversation_id:
            self.select_conversation(self.store.default_conversation().id)
        return hidden

    def restore_conversation(self, conversation_id: str):
        return self.store.hide_conversation(conversation_id, hidden=False)

    def conversation_removal_inventory(self, conversation_id: str):
        return self.store.conversation_removal_inventory(conversation_id,
                                                         self.owned_roots())

    def delete_conversation_permanently(self, conversation_id: str):
        targets = self._sidecar_targets(self.store.conversation_rows(conversation_id))
        report = self.store.delete_conversation_permanently(conversation_id,
                                                            self.owned_roots())
        self._settle_sidecars(targets)
        if report is not None and self._conversation_id == conversation_id:
            self.select_conversation(self.store.default_conversation().id)
        return report

    # -- clearing a Session's history (the Session stays) --------------------
    def history_clear_problem(self, conversation_id: str) -> str:
        """Why this Session's history cannot be cleared right now, or "".

        Anything that may still write to one of its messages refuses it:
        monitoring recording into it; a stopped run's capture still saving its
        last message, or its end-of-run write not landed yet; a message saved
        but not yet handed to a processor; or a message running or queued in
        any processor (manual Retry or Transcribe anyway included).
        """
        conversation = self.store.get_conversation(conversation_id)
        if conversation is None:
            return "That Session no longer exists."
        runs = set(self.store.session_ids_for_conversation(conversation_id))
        if self.capture is not None and (
                self._capture_conversation_id == conversation_id
                or (self.session is not None and self.session.id in runs)):
            return ("Monitoring is recording into this Session. Stop monitoring "
                    "first, then clear it.")
        self._reap()
        lingering = self._lingering_capture
        if lingering is not None and getattr(lingering.session, "id", None) in runs:
            return ("The last message from Stop is still being saved into this "
                    "Session. Wait a moment, then try again.")
        self._reap_session_ends()
        if any(end.session_id in runs for end in self._session_ends):
            return ("The end of the last monitoring run is still being recorded "
                    "in this Session. Wait a moment, then try again.")
        ids = {tx.id: tx for tx in self.store.conversation_rows(conversation_id)}
        if any(tx_id in ids for tx_id in self._unprocessed):
            return ("A message in this Session is waiting to be processed. Wait "
                    "for it to finish, then try again.")
        if any(self._held_by_a_processor(tx_id) for tx_id in ids):
            return ("A message in this Session is still being processed or is "
                    "queued. Wait for it to finish, then try again.")
        return ""

    def history_inventory(self, conversation_id: str):
        return self.store.history_inventory(conversation_id, self.owned_roots())

    def clear_conversation_history(self, conversation_id: str, scope: str):
        """Clear a Session's history in *scope*; keep the Session.

        The check and the clear are one step with respect to manual
        admission (Retry, Transcribe anyway hold the same claim), so nothing
        can be queued for one of its messages in between. Raises
        ProcessingBusy with the reason when refused.
        """
        with self._row_claims:
            problem = self.history_clear_problem(conversation_id)
            if problem:
                raise ProcessingBusy(problem)
            targets = self._sidecar_targets(self.store.conversation_rows(conversation_id))
            report = self.store.clear_conversation_history(
                conversation_id, scope, self.owned_roots())
        self._settle_sidecars(targets)
        if report is not None:
            self.events.publish("history-cleared", report)
        return report

    def retry_leftover_deletions(self):
        return self.store.retry_leftover_deletions(self.owned_roots())

    @property
    def capture_conversation_id(self) -> str:
        """Where the *running* capture files its transmissions.

        Fixed at Start Monitoring and untouched by tab switching, so an
        operator who wanders off to read history cannot misfile live traffic.
        """
        return self._capture_conversation_id

    def restore_selected_conversation(self) -> str:
        """Re-select the thread the operator last had open, if it still exists."""
        saved = getattr(self.config.session, "conversation_id", "") or ""
        if saved and self.store.get_conversation(saved) is not None:
            self._conversation_id = saved
        return self.conversation_id

    #: How much of the thread the window restores on open. Bounded so a
    #: long-running installation does not build thousands of widgets at
    #: startup, and large enough that a day's traffic is all there.
    HISTORY_LIMIT = 500

    def recent_transmissions(self, limit: Optional[int] = None, *,
                             conversation_id: Optional[str] = None,
                             newest_first: bool = False,
                             include_hidden: bool = False) -> List[Transmission]:
        """The message thread for one named Session.

        Across monitoring runs, deliberately. Stopping and restarting
        monitoring is not the end of the operator's log; it is a pause in one
        continuous radio watch, and every run filed under this thread belongs
        to it.
        """
        limit = self.HISTORY_LIMIT if limit is None else limit
        return self.store.conversation_transmissions(
            conversation_id or self.conversation_id, limit=limit,
            newest_first=newest_first, include_hidden=include_hidden)

    def search(self, query: str = "", **filters) -> List[Transmission]:
        """Search inside the named Session being viewed.

        Scoped by default rather than globally, because search is reached from
        a Session tab and returning another Session's traffic into that tab is
        the same misfiling the thread itself refuses. Pass
        ``conversation_id=None`` explicitly to search everything.
        """
        filters.setdefault("conversation_id", self.conversation_id)
        # Store.search matches published words only (a withheld guess is
        # not traffic), before its limit.
        return self.store.search(query, **filters)

    def retry(self, tx_id: str, source_language: Optional[str] = None) -> bool:
        """Retry a recording - monitoring or not. With *source_language*, the
        operator confirms it is speech in that language (see
        ProcessingPipeline.retry)."""
        pipeline = self._processing_pipeline()
        if pipeline is None:
            return False
        with self._row_claims:
            if source_language:
                return pipeline.retry(tx_id, source_language=source_language)
            return pipeline.retry(tx_id)

    def transcribe_as_speech(self, tx_id: str,
                             source_language: Optional[str] = None) -> bool:
        """The operator says this recording is speech: transcribe it again,
        in *source_language* or - None - with its language detected
        automatically, then translate it; one action, one job. Works on a
        skipped, held, failed or finished recording; the raw result,
        corrections (kept as earlier versions) and the audio are kept, and
        other recordings keep the Session's own language setting."""
        pipeline = self._processing_pipeline()
        if pipeline is None:
            return False
        with self._row_claims:
            return pipeline.retry(tx_id, source_language=source_language,
                                  confirm_speech=True)

    def transcribe_anyway(self, tx_id: str) -> bool:
        """Force transcription of a recording the classifier routed away.

        The WAV is already on disk, so this needs no live session: it works
        after monitoring stops and after the application has been quit and
        reopened. The saved transmission carries its own session metadata,
        source-language mode and target language, so the result is the same as
        it would have been at capture time.
        """
        pipeline = self._processing_pipeline()
        if pipeline is None:
            return False
        with self._row_claims:
            return pipeline.force_transcribe(tx_id)

    def signal_metadata(self):
        """Measured RF metadata, when a signal source is supplying it."""
        source = getattr(self, "_signal_source", None)
        return source.metadata() if source is not None else None

    def readiness(self, run_smoke_tests: bool = True,
                  microphone_permission: Optional[str] = None):
        """Run Field Check against the current configuration.
        *microphone_permission*: readiness.microphone_authorization(), read
        by the caller on the GUI thread (Qt's permission API lives there)."""
        from .readiness import field_check

        extra = {}
        # From memory, not the store: this runs on a worker thread.
        selected = self._conversation_id or self._default_conversation_cache
        chosen = self._save_path_cache.get(selected, "")
        if chosen:
            # The selected Session's actual destination, not only the
            # standard Recordings folder.
            extra["save_path"] = chosen
        report = field_check(self.config, run_smoke_tests=run_smoke_tests,
                             mode=self.mode, microphone_permission=microphone_permission,
                             **extra)
        if chosen:
            # This worker's probe is the latest known state of the path, for
            # save_path_info(probe=False) and the transcript requeue.
            check = report.get("Recording directory writable")
            data = getattr(check, "data", None) or {}
            if data.get("save_path") == chosen:
                self._record_preflight(chosen, data.get("reason", ""))
        return report

    def correct(self, tx_id: str, transcript: Optional[str] = None,
                translation: Optional[str] = None,
                notes: Optional[str] = None) -> Optional[Transmission]:
        """Record an operator correction without touching the originals."""
        tx = self.store.review_transmission(tx_id, transcript=transcript,
                                            translation=translation, notes=notes)
        if tx is not None:
            self.events.publish("updated", tx)
        return tx

    def approve(self, tx_id: str) -> Optional[Transmission]:
        """Acknowledge the existing result without changing its words."""
        tx = self.store.review_transmission(tx_id, approve=True)
        if tx is not None:
            self.events.publish("updated", tx)
        return tx

    def set_tags(self, tx_id: str, tags: List[str]) -> Optional[Transmission]:
        tx = self.store.get_transmission(tx_id)
        if tx is None:
            return None
        tx.tags = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
        self.store.save_transmission(tx)
        self.events.publish("updated", tx)
        return tx

    def bookmark(self, tx_id: str, value: bool = True) -> Optional[Transmission]:
        tx = self.store.get_transmission(tx_id)
        if tx is None:
            return None
        tx.bookmarked = value
        self.store.save_transmission(tx)
        self.events.publish("updated", tx)
        return tx

    def review_queue(self, conversation_id: Optional[str] = _UNSCOPED
                     ) -> List[Transmission]:
        """The review queue for the named Session being viewed."""
        if conversation_id is _UNSCOPED:
            conversation_id = self.conversation_id
        return self.store.review_queue(conversation_id=conversation_id)

    def close(self, wait: bool = True, timeout: Optional[float] = None,
              start_cleanup: bool = True) -> bool:
        """Shut down in order, closing engines and the store last - and only
        when nothing can still use them.

        Order: the capture settles (its stopper thread has joined the audio
        thread, closed the source and run the final flush, so the last
        transmission has been handed over); anything it saved that no
        processor accepted is handed to one; the processor finishes what it
        accepted and its workers end; stragglers end; other store users - a
        digital analysis saving its result - finish; then, on a cleanup
        thread of its own, the engines close (each once) and then the store.
        Each step waits for the previous to be *complete*, never merely timed
        out, and returns False with nothing closed if it is not.

        Once called, Quit is pending (:attr:`closing`): nothing new starts,
        accepted work and the final capture hand-off finish. Once the final
        cleanup has been handed to its thread, :attr:`cleaning` is set: from
        that moment the store may close at any time and nothing on the
        calling side may read it. ``wait=True`` (the command line, tests)
        blocks until done or until ``timeout`` and re-raises a cleanup
        failure; ``wait=False`` (the window) never joins a thread and never
        closes a resource itself. A second call while the cleanup thread is
        running does not start another; a failed cleanup is retried from
        where it stopped, never re-closing what closed.
        """
        if self._closed:
            return True
        if self._close_in_progress:
            return False
        pending = getattr(self, "_mode_transition", None)
        if pending is not None:
            # Quitting ends the request; the transfer gate must not stay shut.
            pending.abandon(f"{pending.target.title} was not turned on: "
                            f"the application is closing.")
        self._close_in_progress = True
        try:
            return self._close(wait, timeout, start_cleanup)
        finally:
            self._close_in_progress = False

    @property
    def ready_for_cleanup(self) -> bool:
        """Every user of the store has finished; only the final cleanup is left.

        The window checks this, shuts every route it has to the store - menus,
        shortcuts, controls, its event drain - and only then calls
        :meth:`start_final_cleanup`. Until it does, the store stays open.
        """
        return self._ready_for_cleanup

    def start_final_cleanup(self) -> None:
        """Begin closing engines and the store, on the cleanup thread.

        Only valid once :attr:`ready_for_cleanup`; the caller has by then
        stopped reading the store itself. Starting twice is harmless.
        """
        if not self._ready_for_cleanup:
            raise RuntimeError("the application is not ready for its final cleanup")
        self._final.start()

    @property
    def cleaning(self) -> bool:
        """The final cleanup has begun: the store may close at any moment."""
        return self._final.started

    @property
    def cleanup_error(self) -> str:
        """Why the last cleanup attempt failed, or "" - it will be retried."""
        error = self._final.error
        return f"{type(error).__name__}: {error}" if error is not None else ""

    def _close(self, wait: bool, timeout: Optional[float],
               start_cleanup: bool = True) -> bool:
        from time import monotonic, sleep

        self._closing = True
        deadline = None if timeout is None else monotonic() + timeout

        def remaining() -> Optional[float]:
            return None if deadline is None else max(0.0, deadline - monotonic())

        def out_of_time() -> bool:
            left = remaining()
            return left is not None and left <= 0

        def finish() -> bool:
            # 6. Engines, then the store - on the cleanup thread, once.
            if self._final.running:
                if wait:
                    self._final.join(remaining())
                else:
                    return False
            if self._final.error is not None and not self._final.running:
                if wait:
                    raise self._final.error
                # Retry: a fresh attempt resumes from what is still open.
            if not self._closed and not self._final.running:
                self._final.start()
                if wait:
                    self._final.join(remaining())
                    if self._final.error is not None:
                        raise self._final.error
            return self._closed

        if self._final.started:
            return finish()            # everything before it is already done

        self.stop_session()

        # 1. The capture, first: until it has settled it can still produce
        #    the final transmission, and the processor must still be there
        #    to take it.
        capture = self._lingering_capture
        if capture is not None:
            # A source whose stop failed is still this capture's: the retry
            # runs only the part that did not succeed, on its own thread.
            capture.retry_stop_source()
            if wait:
                capture.wait_settled(timeout=remaining())
            self._reap()
            if self._lingering_capture is not None:
                self.capture_error = getattr(capture, "source_error", "") or ""
                return False
        self.capture_error = ""

        # 2. Whatever a capture saved that nothing accepted.
        self._adopt_unprocessed()

        # 3. The processor finishes what it accepted, then its workers end.
        pipeline = self.standalone_pipeline
        if pipeline is not None:
            if wait:
                while pipeline.pending:
                    if out_of_time():
                        return False
                    left = remaining()
                    pipeline.wait_until_idle(
                        timeout=1.0 if left is None else min(1.0, left))
            if pipeline.stop_if_idle(wait=False):
                if not pipeline.finished:
                    self._track_retired(pipeline)  # leaving; waited for below
                self.standalone_pipeline = None
                self._standalone_mode = None
            else:
                return False           # still working; everything stays open

        # 3b. The receiver: its stream and dsd-neo are gone with the capture
        #     above; rigctl closes and an SDR++ we started is stopped, on the
        #     receiver's own thread. One owner, waited for like every other
        #     straggler - a failure is reported, never counted as done.
        receiver = getattr(self, "_receiver", None)
        if receiver is not None:
            handle = receiver.begin_shutdown()
            if wait:
                handle.join(remaining())
            if not handle.settled:
                return False
            if handle.error is not None:
                # Not done: a failure here is reported and the close is
                # retried (the controller keeps what did not end and tries
                # again on the next begin_shutdown), never counted as success.
                self.receiver_error = f"the receiver did not shut down: {handle.error}"
                if not self._receiver_failure_reported:
                    self._receiver_failure_reported = True
                    log.error("receiver shutdown failed: %s", handle.error)
                    self.events.publish("audio-status", {
                        "kind": "receiver-shutdown-failed",
                        "message": f"The receiver did not shut down cleanly: {handle.error}. "
                                   f"SDR++ may still be running; quit it yourself, and "
                                   f"BabelFishR will finish quitting."})
                return False
            self.receiver_error = ""

        # 4. Every worker has actually ended - nothing is joined on this
        #    thread unless the caller asked to wait.
        if wait:
            for straggler in list(self._retired):
                for thread in straggler.worker_threads():
                    thread.join(timeout=remaining())
        self._reap()
        if self._retired:
            return False               # a thread can still reach the engines

        # 5. Every other user of the store.
        if wait:
            while self.active_operations():
                if out_of_time():
                    return False
                sleep(0.05)
        with self._activity_lock:
            if self._activities:
                return False
            # Nothing can register from here: closing is set and the check
            # above happened under the same lock.

        # 5b. The end of the run, recorded. A failed write is retried, never
        #     skipped: the store does not close over a run left open.
        self._reap_session_ends()
        for end in self._session_ends:
            if end.error is not None and not end.running:
                end.start()
        if wait:
            for end in list(self._session_ends):
                end.join(remaining())
        self._reap_session_ends()
        if self._session_ends:
            return False

        # 5c. Portable transcripts requested so far are attempted (a failed
        #     one is recorded, not retried here); then the writer stops.
        if not self.portable.stop(timeout=remaining() if wait else 0.0):
            return False

        # 6. Only the final cleanup is left. A caller with routes of its own
        #    to the store (the window) shuts them first and then asks for it.
        self._ready_for_cleanup = True
        if not start_cleanup:
            return False
        return finish()

    def _close_resources(self) -> None:
        """The last step, run on the cleanup thread: engines once, then the
        store. Whatever closed stays closed if a later step fails; the retry
        resumes with what is still open."""
        for name in ("transcription", "translation"):
            engine = getattr(self, name)
            if engine is not None:
                engine.close()
                setattr(self, name, None)
        if not self._store_closed:
            self.store.close()
            self._store_closed = True
        self._closed = True
