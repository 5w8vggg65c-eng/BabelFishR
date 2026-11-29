"""Map the packaged selftest's five voice bursts to what was recorded.

usage: python3 selftest_map.py WORKDIR OUT.json

WORKDIR is a fresh `BabelFishR selftest --workdir WORKDIR` run: the fixture
it replayed (selftest.wav), the recordings it saved and its database. Each
recording is placed in the fixture by its start time relative to the
session's (the replay's clock), and the placement is checked sample by
sample (within 1 LSB: a replayed WAV is re-encoded from float). Each labelled
voice interval of babelfishr.testing.standard_fixture is then reported as
intact, merged (shares its recording with other bursts), split (spread over
more than one recording), or lost (not covered). Standard library only.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pathlib
import sqlite3
import struct
import sys
import wave

#: standard_fixture(48 000) at 2aa3d3d: the bursts the selftest expects
#: (voice, longer than 0.1 s), and the other events in it.
VOICE = [("es", 1.50, 4.50), ("en", 6.68, 7.88), ("de", 12.26, 16.76),
         ("fr", 20.60, 22.80), ("en", 24.58, 27.18)]
OTHER = [("static burst", 9.86, 10.76), ("0.06 s blip", 19.14, 19.20)]
#: SHA-256 of that fixture as written from the source tree (Linux, numpy).
SOURCE_FIXTURE_SHA256 = "2d1aaecd03c5f451f84088ef3db757775bea4e226ac50b860188b9d18953e192"


def samples(path):
    with wave.open(str(path), "rb") as handle:
        rate, count = handle.getframerate(), handle.getnframes()
        data = handle.readframes(count)
    return rate, struct.unpack(f"<{count}h", data)


def when(text):
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


work = pathlib.Path(sys.argv[1])
fixture_path = work / "selftest.wav"
rate, fixture = samples(fixture_path)
digest = hashlib.sha256(fixture_path.read_bytes()).hexdigest()
db = sqlite3.connect(work / "selftest.sqlite3")
session_start = when(db.execute("select started_at from sessions").fetchone()[0])
records = []
for tx_id, started, duration, audio, state, kind, meta in db.execute(
        "select id, started_at, duration, audio_path, state, content_class, signal_metadata "
        "from transmissions order by started_at"):
    start = (when(started) - session_start).total_seconds()
    entry = {"id": tx_id, "start_s": round(start, 4), "duration_s": duration,
             "state": state, "content_class": kind,
             "segment": json.loads(meta or "{}").get("segment"), "wav": None}
    if audio and pathlib.Path(audio).exists():
        wav_rate, wav = samples(audio)
        offset = round(start * rate)
        window = fixture[offset:offset + len(wav)]
        worst = max((abs(a - b) for a, b in zip(window, wav)), default=None)
        entry["wav"] = {"name": pathlib.Path(audio).name, "seconds": len(wav) / wav_rate,
                        "fixture_from_s": round(offset / rate, 4),
                        "fixture_to_s": round((offset + len(wav)) / rate, 4),
                        "max_sample_difference_lsb": worst,
                        "matches_fixture_at_that_time": worst is not None and worst <= 1
                        and len(window) == len(wav)}
    records.append(entry)


def covering(a, b):
    return [r for r in records if r["wav"] and r["wav"]["fixture_from_s"] < b
            and r["wav"]["fixture_to_s"] > a]


bursts = []
for label, a, b in VOICE:
    found = covering(a, b)
    covered = sum(min(b, r["wav"]["fixture_to_s"]) - max(a, r["wav"]["fixture_from_s"])
                  for r in found)
    if not found:
        verdict = "lost"
    elif covered < (b - a) - 0.01:
        verdict = "partly lost"
    elif len(found) > 1:
        verdict = "split across " + ", ".join(r["id"] for r in found)
    else:
        others = [f"{lab} {x:.2f}-{y:.2f}" for lab, x, y in VOICE + OTHER
                  if (lab, x, y) != (label, a, b) and covering(x, y) and
                  covering(x, y)[0]["id"] == found[0]["id"]]
        verdict = ("merged with " + "; ".join(others)) if others else "intact"
    bursts.append({"burst": f"{label} {a:.2f}-{b:.2f} s", "recordings": [r["id"] for r in found],
                   "verdict": verdict})

gaps = [round(VOICE[i + 1][1] - VOICE[i][2], 2) for i in range(len(VOICE) - 1)]
events = sorted(VOICE + OTHER, key=lambda e: e[1])
quiet = [round(events[i + 1][1] - events[i][2], 2) for i in range(len(events) - 1)]
result = {"fixture_sha256": digest, "fixture_matches_source": digest == SOURCE_FIXTURE_SHA256,
          "records": records, "bursts": bursts,
          "gaps_between_voice_bursts_s": gaps, "quiet_between_all_events_s": quiet}
pathlib.Path(sys.argv[2]).write_text(json.dumps(result, indent=2), encoding="utf-8")
print(json.dumps(result, indent=2))
