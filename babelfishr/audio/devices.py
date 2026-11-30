"""Audio input device discovery and stable device identity.

Wraps ``sounddevice`` (PortAudio) but never requires it at import time: the
device list, the CLI and the tests must all work on a machine with no audio
backend at all, which is exactly the situation in CI.

The important thing this module does is refuse to identify a device by its
PortAudio index. Indices are positions in a list that is rebuilt every time
anything is plugged in, unplugged or woken up, so the index that meant "USB
Audio CODEC" this morning can mean "MacBook Air Microphone" this afternoon.

A field operator watching a radio must never be handed the laptop's own
microphone because a USB interface came back on a different index. So a
selection the operator makes is persisted as a :class:`DeviceIdentity` - the
CoreAudio UID where macOS will give us one, otherwise the exact name plus host
API plus channel count plus transport - and restored with
:func:`resolve_identity`, which returns nothing at all rather than something
else.
"""

from __future__ import annotations

import dataclasses
import logging
import threading
import urllib.parse
from typing import Any, Dict, List, Optional

from . import coreaudio

log = logging.getLogger(__name__)

#: Names macOS gives the microphone built into the machine. Used only as a
#: fallback: CoreAudio's transport type is authoritative when we can read it.
BUILTIN_NAME_HINTS = (
    "macbook pro microphone", "macbook air microphone", "macbook microphone",
    "built-in microphone", "built-in input", "internal microphone",
    "imac microphone", "mac mini microphone", "mac studio microphone",
    "display audio",
)

_IDENTITY_SCHEME = "babelfishr-input"
_IDENTITY_VERSION = "1"


class AudioBackendUnavailable(RuntimeError):
    """Raised when a real capture is attempted without a working PortAudio."""


class InputDeviceMissing(AudioBackendUnavailable):
    """The device the operator chose is not present.

    Deliberately its own exception type: everything above this must be able to
    tell "the radio interface is unplugged" apart from "there is no audio
    backend", because the first has a specific and recoverable answer and the
    second does not.
    """

    def __init__(self, identity: "DeviceIdentity", message: str = ""):
        self.identity = identity
        super().__init__(message or (
            f"the selected audio input is not connected: {identity.describe()}"))


class AmbiguousInputDevice(AudioBackendUnavailable):
    """More than one connected device is indistinguishable from the saved one.

    Two identical USB interfaces with no CoreAudio UID between them produce
    byte-for-byte identical identities. There is no observable property that
    tells them apart, so there is no way to know which one the operator meant -
    and one of them may be carrying the radio while the other carries nothing.

    Picking either would be a coin flip presented to the operator as a fact.
    So this is raised instead, and capture does not start.
    """

    def __init__(self, identity: "DeviceIdentity", candidates=(),
                 message: str = ""):
        self.identity = identity
        self.candidates = list(candidates)
        super().__init__(message or (
            f"{len(self.candidates)} connected inputs are indistinguishable "
            f"from the one you selected ({identity.describe()}). BabelFishR "
            f"cannot safely determine which interface is carrying the radio, "
            f"so it will not start."))


class InputNotSelected(RuntimeError):
    """Monitoring was requested before an input was deliberately chosen.

    A remembered device is not the same as a chosen one. Starting a watch on
    "whatever the system default happens to be" is exactly how an operator ends
    up recording the room, so it is refused outright rather than defaulted.
    """


@dataclasses.dataclass(frozen=True)
class DeviceIdentity:
    """A way to name one audio input that survives replugging and rebooting.

    ``uid`` is the CoreAudio device UID and is decisive on its own. When it is
    empty - a non-Mac host, or a device CoreAudio would not tell us about - the
    remaining fields are matched together, because none of them is sufficient
    alone. The PortAudio index is deliberately not part of this at all.
    """

    uid: str = ""
    name: str = ""
    host_api: str = ""
    channels: int = 0
    transport: str = ""
    label: str = ""
    """What the operator saw when they chose it. Only ever used in messages."""

    @property
    def empty(self) -> bool:
        return not (self.uid or self.name)

    @property
    def is_builtin(self) -> bool:
        if self.transport:
            return self.transport in coreaudio.BUILTIN_TRANSPORTS
        return _looks_builtin(self.name)

    @property
    def basis(self) -> str:
        """Which of the two identification schemes this identity relies on."""
        return "coreaudio-uid" if self.uid else "composite"

    def token(self) -> str:
        """A single string that can live in a settings file."""
        if self.empty:
            return ""
        fields = [("v", _IDENTITY_VERSION)]
        for key, value in (("uid", self.uid), ("name", self.name),
                           ("api", self.host_api), ("transport", self.transport),
                           ("label", self.label)):
            if value:
                fields.append((key, value))
        if self.channels:
            fields.append(("ch", str(self.channels)))
        return f"{_IDENTITY_SCHEME}:?" + urllib.parse.urlencode(fields)

    @classmethod
    def parse(cls, token: Optional[str]) -> "DeviceIdentity":
        """Read a token back. Anything unrecognisable yields an empty identity."""
        text = (token or "").strip()
        if not text:
            return cls()
        if not text.startswith(f"{_IDENTITY_SCHEME}:"):
            # A bare name from an older settings file. Honour it as a composite
            # identity rather than discarding the operator's choice.
            return cls(name=text, label=text)
        query = text.split("?", 1)[1] if "?" in text else ""
        fields = dict(urllib.parse.parse_qsl(query, keep_blank_values=False))
        try:
            channels = int(fields.get("ch", "0"))
        except ValueError:
            channels = 0
        return cls(uid=fields.get("uid", ""), name=fields.get("name", ""),
                   host_api=fields.get("api", ""), channels=channels,
                   transport=fields.get("transport", ""),
                   label=fields.get("label", ""))

    def describe(self) -> str:
        parts = [self.label or self.name or "(unnamed input)"]
        details = []
        if self.host_api:
            details.append(self.host_api)
        if self.channels:
            details.append(f"{self.channels} ch")
        if self.transport and self.transport != "unknown":
            details.append(self.transport)
        if details:
            parts.append("(" + ", ".join(details) + ")")
        if self.uid:
            parts.append(f"[uid {self.uid}]")
        return " ".join(parts)

    def matches(self, device: "AudioDevice") -> str:
        """``"uid"``, ``"composite"`` or ``""``. Never matches on index."""
        if self.uid and device.uid:
            return "uid" if self.uid == device.uid else ""
        if self.uid and not device.uid:
            # We recorded a UID and this device has none. Falling back to the
            # name here is how a different device gets picked up, so we do not.
            return ""
        if not self.name:
            return ""
        if self.name != device.name:
            return ""
        if self.host_api and device.host_api and self.host_api != device.host_api:
            return ""
        if self.channels and device.max_input_channels != self.channels:
            return ""
        if (self.transport and device.transport
                and self.transport != device.transport):
            return ""
        return "composite"


@dataclasses.dataclass(frozen=True)
class DeviceMatch:
    """One device, positively identified.

    A DeviceMatch only ever exists when exactly one connected device matches.
    There is deliberately no "ambiguous" flag on it: a flag can be ignored, and
    the previous version of this code proved that by attaching one to the first
    of several candidates and handing it out anyway.
    """

    device: "AudioDevice"
    basis: str
    """``"uid"`` or ``"composite"``."""


@dataclasses.dataclass(frozen=True)
class InputResolution:
    """What a saved identity resolves to right now.

    ``state`` is one of:

    ``resolved``   exactly one connected device matches; ``device`` is it.
    ``missing``    nothing matches. Not "use something else" - nothing.
    ``ambiguous``  several match and nothing distinguishes them. ``candidates``
                   lists them so the operator can be shown what the choice is.
    """

    state: str
    device: Optional["AudioDevice"] = None
    basis: str = ""
    candidates: tuple = ()

    @property
    def resolved(self) -> bool:
        return self.state == "resolved"

    @property
    def ambiguous(self) -> bool:
        return self.state == "ambiguous"

    @property
    def missing(self) -> bool:
        return self.state == "missing"

    def match(self) -> Optional[DeviceMatch]:
        """The device, but only when it is unambiguously the right one."""
        if not self.resolved or self.device is None:
            return None
        return DeviceMatch(self.device, self.basis)


@dataclasses.dataclass(frozen=True)
class AudioDevice:
    index: int
    name: str
    max_input_channels: int
    default_sample_rate: float
    host_api: str = ""
    is_default: bool = False
    uid: str = ""
    """CoreAudio device UID, when macOS gave us one."""

    transport: str = ""
    """``builtin``, ``usb``, ``bluetooth``, ``virtual``... when known."""

    @property
    def id(self) -> str:
        """Legacy selector. Contains the index, so never persist this."""
        return f"{self.index}:{self.name}"

    @property
    def usable(self) -> bool:
        return self.max_input_channels > 0

    @property
    def is_builtin(self) -> bool:
        """True for the microphone built into the Mac itself."""
        if self.transport:
            return self.transport in coreaudio.BUILTIN_TRANSPORTS
        return _looks_builtin(self.name)

    @property
    def is_external(self) -> bool:
        return not self.is_builtin

    @property
    def identity(self) -> DeviceIdentity:
        return DeviceIdentity(
            uid=self.uid, name=self.name, host_api=self.host_api,
            channels=self.max_input_channels, transport=self.transport,
            label=self.name)

    def describe(self) -> str:
        marker = " (system default)" if self.is_default else ""
        kind = f" - {self.transport}" if self.transport else ""
        return (f"[{self.index}] {self.name}{marker} - "
                f"{self.max_input_channels} ch @ {self.default_sample_rate:.0f} Hz"
                f"{f' - {self.host_api}' if self.host_api else ''}{kind}")

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["id"] = self.id
        d["identity"] = self.identity.token()
        d["is_builtin"] = self.is_builtin
        return d


def _looks_builtin(name: str) -> bool:
    lowered = (name or "").lower()
    return any(hint in lowered for hint in BUILTIN_NAME_HINTS)


_SOUNDDEVICE_LOCK = threading.Lock()
_SOUNDDEVICE_FAILED: list = []        # [reason] once the import has failed


def _sounddevice():
    """The sounddevice module, or None. A plain import (it waits for an
    import another thread has started, and returns a finished module). A
    failed import is remembered and not retried, under a lock: a
    failing import (no PortAudio library) searches for the library with a
    subprocess every time, and retried on every status call - from the GUI
    thread and from readiness workers at once - that crashed the process
    (Linux test run). A newly installed PortAudio is seen after a restart."""
    with _SOUNDDEVICE_LOCK:
        if _SOUNDDEVICE_FAILED:
            return None
        try:
            import sounddevice  # type: ignore

            return sounddevice
        except Exception as exc:  # noqa: BLE001 - any import failure means "no backend"
            log.debug("sounddevice unavailable: %s", exc)
            _SOUNDDEVICE_FAILED.append(str(exc))
            return None


def backend_available() -> bool:
    return _sounddevice() is not None


# --- PortAudio's device list -------------------------------------------
#
# PortAudio reads the list of devices once, when it is initialised, and never
# again. On a Mac that meant a USB input plugged in after launch - the AIOC
# cable, a radio interface - never appeared, not even after Rescan, and one
# that was unplugged and plugged back in could not be reopened: PortAudio
# still held the entry for the device that had gone, and a returning USB
# device is a new CoreAudio object. CoreAudio itself is always current, so
# its set of connected inputs decides when PortAudio must read its list
# again.
#
# Re-reading means terminating and re-initialising PortAudio, which is only
# safe while no stream is open: every stream this application opens is
# counted (note_stream_opened / note_stream_closed, in LiveAudioSource), and
# opening, closing, listing and re-reading all happen under one lock. While
# a stream is open the list is left as it is; it is re-read once the stream
# closes - which is exactly when a lost input is being looked for again.

_BACKEND_LOCK = threading.RLock()
_open_streams = 0
#: CoreAudio's connected input UIDs when PortAudio last read its list; None
#: until the first listing, so the first listing reads it afresh.
_backend_inputs: Optional[frozenset] = None


def backend_lock() -> "threading.RLock":
    """Held while a stream is opened or closed and while the list is read."""
    return _BACKEND_LOCK


def note_stream_opened() -> None:
    global _open_streams
    with _BACKEND_LOCK:
        _open_streams += 1


def note_stream_closed() -> None:
    global _open_streams
    with _BACKEND_LOCK:
        _open_streams = max(0, _open_streams - 1)


def open_streams() -> int:
    with _BACKEND_LOCK:
        return _open_streams


def refresh_backend(force: bool = False) -> bool:
    """Make PortAudio read its device list again if the connected inputs
    changed since it last did (or always, with *force*). True when it did.

    Never while a stream is open, and never on a guess: when CoreAudio
    cannot say what is connected the list is only re-read on *force*.
    """
    global _backend_inputs
    sd = _sounddevice()
    if sd is None:
        return False
    terminate = getattr(sd, "_terminate", None)
    initialize = getattr(sd, "_initialize", None)
    if not (callable(terminate) and callable(initialize)):
        return False
    present = coreaudio.present_input_uids()
    with _BACKEND_LOCK:
        if _open_streams:
            return False
        if not force and (present is None or present == _backend_inputs):
            return False
        try:
            terminate()
        except Exception as exc:  # noqa: BLE001 - e.g. not initialised: go on
            log.warning("could not release the audio device list: %s", exc)
        try:
            initialize()
        except Exception as exc:  # noqa: BLE001
            # Nothing can be listed or opened until this succeeds; the next
            # listing tries again (force: PortAudio is not initialised).
            log.warning("could not read the audio device list again: %s", exc)
            _backend_inputs = None
            return False
        _backend_inputs = present
        log.info("audio device list read again (%s)",
                 "requested" if force else "connected inputs changed")
        return True


def backend_status() -> str:
    sd = _sounddevice()
    if sd is None:
        return ("PortAudio backend unavailable: install the 'audio' extra "
                "(pip install 'babelfishr[audio]'). Replay mode still works.")
    try:
        return f"PortAudio {sd.get_portaudio_version()[1]}"
    except Exception as exc:  # noqa: BLE001
        return f"sounddevice present but PortAudio failed to initialise: {exc}"


def list_input_devices() -> List[AudioDevice]:
    """Every device that can capture. Empty list when no backend is present.

    CoreAudio is consulted for a UID and a transport type where it can be, and
    ignored entirely where it cannot. A device with no UID is still usable; it
    just falls back to composite identification.
    """
    sd = _sounddevice()
    if sd is None:
        return []
    # An input plugged in, unplugged or replugged since PortAudio last looked
    # is only listed correctly once PortAudio has read its list again.
    refresh_backend()
    try:
        with _BACKEND_LOCK:
            raw = sd.query_devices()
            host_apis = sd.query_hostapis()
            try:
                default_input = sd.default.device[0]
            except Exception:  # noqa: BLE001
                default_input = None
    except Exception as exc:  # noqa: BLE001
        log.warning("could not query audio devices: %s", exc)
        return []

    native = coreaudio.input_index()

    devices: List[AudioDevice] = []
    for index, info in enumerate(raw):
        channels = int(info.get("max_input_channels", 0))
        if channels <= 0:
            continue
        api_index = int(info.get("hostapi", -1))
        api_name = ""
        if 0 <= api_index < len(host_apis):
            api_name = str(host_apis[api_index].get("name", ""))
        name = str(info.get("name", f"device {index}"))
        match = native.get(name)
        # Only trust the CoreAudio row when the channel count agrees; a
        # mismatch means we matched the wrong device by name.
        if match is not None and match.input_channels != channels:
            match = None
        devices.append(AudioDevice(
            index=index,
            name=name,
            max_input_channels=channels,
            default_sample_rate=float(info.get("default_samplerate", 48000.0)),
            host_api=api_name,
            is_default=(default_input is not None and index == default_input),
            uid=match.uid if match else "",
            transport=match.transport if match else "",
        ))
    return devices


def resolve_input(identity: Optional[DeviceIdentity],
                  devices: Optional[List[AudioDevice]] = None
                  ) -> InputResolution:
    """What the operator's saved selection resolves to, including "cannot tell".

    The only function permitted to restore a persisted selection. It never
    falls back to the system default, never falls back to the built-in
    microphone, and never matches on the PortAudio index - so a device that
    comes back on a different index is still found, and a *different* device
    that inherits the old index is not.

    When several connected devices are indistinguishable it reports
    ``ambiguous`` and names them. It does not pick one. An operator who
    selected the second of two identical interfaces would otherwise be given
    the first, and would have no way of knowing: the two look the same in every
    property the operating system exposes, but only one of them has the radio
    plugged into it.
    """
    if identity is None or identity.empty:
        return InputResolution("missing")
    if devices is None:
        devices = list_input_devices()

    for basis in ("uid", "composite"):
        found = [device for device in devices
                 if identity.matches(device) == basis]
        if len(found) == 1:
            return InputResolution("resolved", found[0], basis)
        if len(found) > 1:
            return InputResolution("ambiguous", None, basis, tuple(found))
    return InputResolution("missing")


def resolve_identity(identity: Optional[DeviceIdentity],
                     devices: Optional[List[AudioDevice]] = None
                     ) -> Optional[DeviceMatch]:
    """The chosen device, and only when it is unambiguously the chosen device.

    Returns ``None`` for both "not connected" and "cannot tell which one", so
    a caller that only knows how to check for ``None`` is fail-closed by
    construction. Callers that need to tell the two apart - and to say which
    is which to the operator - use :func:`resolve_input`.
    """
    return resolve_input(identity, devices).match()


def unique_labels(devices: List[AudioDevice]) -> Dict[int, str]:
    """Human-readable labels, disambiguated only where they have to be.

    Two identical USB interfaces produce two identical names. Showing the
    operator the same string twice and asking them to pick is worse than
    useless, so duplicates gain the host API, channel count and current index.
    """
    counts: Dict[str, int] = {}
    for device in devices:
        counts[device.name] = counts.get(device.name, 0) + 1

    labels: Dict[int, str] = {}
    for device in devices:
        label = device.name
        if counts[device.name] > 1:
            details = [part for part in (device.host_api,
                                         f"{device.max_input_channels} ch") if part]
            if device.uid:
                details.append(f"uid {device.uid}")
            else:
                details.append(f"currently input {device.index}")
            label = f"{device.name} ({', '.join(details)})"
        labels[device.index] = label
    return labels


def find_device(selector: Optional[str]) -> Optional[AudioDevice]:
    """Resolve a device by index, identity token, exact id, or name fragment.

    For interactive and command-line use, where the operator is naming a device
    right now and can see the result. Do NOT use it to restore a saved
    selection: an index-based or fragment-based selector can silently land on a
    different device later. :func:`resolve_identity` is the safe path.
    """
    devices = list_input_devices()
    if not devices:
        return None
    if selector is None or str(selector).strip() in ("", "default"):
        for device in devices:
            if device.is_default:
                return device
        return devices[0]

    selector = str(selector).strip()
    if selector.startswith(f"{_IDENTITY_SCHEME}:"):
        # Deliberately the safe wrapper: an identity selector that matches two
        # devices resolves to nothing, not to the first of them.
        match = resolve_identity(DeviceIdentity.parse(selector), devices)
        return match.device if match else None
    if selector.isdigit():
        index = int(selector)
        for device in devices:
            if device.index == index:
                return device
        return None
    for device in devices:
        if device.id == selector or device.name == selector:
            return device
    lowered = selector.lower()
    for device in devices:
        if lowered in device.name.lower():
            return device
    return None


def default_input_device() -> Optional[AudioDevice]:
    """The system default input. Only ever returned when explicitly asked for."""
    return find_device(None)


__all__ = [
    "AmbiguousInputDevice", "AudioBackendUnavailable", "AudioDevice",
    "DeviceIdentity", "DeviceMatch", "InputDeviceMissing", "InputNotSelected",
    "InputResolution", "backend_available", "backend_lock", "backend_status",
    "default_input_device", "find_device", "list_input_devices",
    "note_stream_closed", "note_stream_opened", "open_streams",
    "refresh_backend", "resolve_identity", "resolve_input", "unique_labels",
]
