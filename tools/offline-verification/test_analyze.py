"""Regression check of analyze.py against the saved run 12 record.

usage: python3 test_analyze.py

fixtures/run12 holds run 12's own records from evidence artifact
15307587165 (verification run 46253721903, attempt 1): timeline.tsv,
app-pids.txt, the calibration and outage outputs, the resolver lines that
named a test process (as mdns.log), tcpdump's counters (tcpdump.err) and a
small extract of the capture (the calibration window, the app's first
lookups in S5, its last packets, and every line of S6). Synthetic runner data
only. The checks are what that run established by hand: the one resolver
line flagged in S6-end is the teardown of the connection the app opened in
S5 (R372), not a request; the app's real lookups still count; S6 had no app
packet or request; the calibration verdicts are unchanged.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
FIXTURE = HERE / "fixtures" / "run12"


def run_analysis(tmp: pathlib.Path) -> dict:
    evidence, raw = tmp / "evidence", tmp / "raw"
    evidence.mkdir()
    raw.mkdir()
    for path in FIXTURE.iterdir():
        target = raw if path.name in ("mdns.log", "packets.txt", "tcpdump.err") else evidence
        shutil.copy(path, target / path.name)
    subprocess.run([sys.executable, "-I", str(HERE / "analyze.py"), str(evidence), str(raw)],
                   check=True, stdout=subprocess.DEVNULL)
    return json.loads((evidence / "summary.json").read_text(encoding="utf-8"))


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        summary = run_analysis(pathlib.Path(tmp))
    phases = {p["phase"].split(" ")[0]: p for p in summary["phases"]}
    calibration = {c["attempt"]: c for c in summary["calibration"]}
    end = phases["S6-end"]
    s6 = [p for name, p in phases.items() if name.startswith("S6-")]
    exit_counters = next((s for s in summary["capture_loss"]["snapshots"]
                          if s["label"] == "tcpdump exit"), {})
    checks = [
        ("S6-end: the R372 line is a teardown, not a request",
         end["app_dns_requests"] == 0 and end["app_dns_teardowns"] == 1,
         end["app_dns_other_events"]),
        ("S6-end: the teardown closes R372, opened in S5-install-chosen",
         bool(end["app_dns_other_events"])
         and "[R372] DNSServiceCreateConnection STOP PID[8067](BabelFishR)" in end["app_dns_other_events"][0]
         and "S5-install-chosen" in end["app_dns_other_events"][0],
         end["app_dns_other_events"]),
        ("no offline violations", summary["offline_violations"] == [],
         [p["phase"] for p in summary["offline_violations"]]),
        ("no offline resolver events to review", summary["offline_review"] == [],
         [p["phase"] for p in summary["offline_review"]]),
        ("S6: no app packet or resolver request in any phase",
         len(s6) == 13 and not any(p["app_packets"] or p["app_dns_requests"] for p in s6),
         [(p["phase"], p["app_packets"], p["app_dns_requests"]) for p in s6]),
        ("S3 download: 4 lookups (requests), 1 connection opened and closed",
         (phases["S3-predownload-start"]["app_dns_requests"],
          phases["S3-predownload-start"]["app_dns_connections"],
          phases["S3-predownload-start"]["app_dns_teardowns"]) == (4, 1, 1),
         phases["S3-predownload-start"]["app_dns_examples"]),
        ("S5 download: 4 lookups (requests), 1 connection opened",
         (phases["S5-install-chosen"]["app_dns_requests"],
          phases["S5-install-chosen"]["app_dns_connections"]) == (4, 1),
         phases["S5-install-chosen"]["app_dns_examples"]),
        ("no unknown resolver operations", not any(p["app_dns_unknown"] for p in phases.values()),
         [p["phase"] for p in phases.values() if p["app_dns_unknown"]]),
        ("calibration verdicts as in run 12",
         [n for n, c in calibration.items() if not c["attributable"]]
         == ["tcp6-direct-by-child", "mdns-query"],
         {n: c["via"] for n, c in calibration.items()}),
        ("calibration resolver clients as in run 12",
         calibration["dns-resolves"]["resolver_log_clients"] == ["bfrcal-ctl:3146"]
         and calibration["bonjour-register-by-child"]["resolver_log_clients"] == ["dns-sd:4098"]
         and calibration["outage-after-1"]["resolver_log_clients"]
         == ["bfrcal-ctl:21428", "bfrcal-ctl:21429"],
         {n: c["resolver_log_clients"] for n, c in calibration.items()}),
        ("run 12's capture counters read (871,951 dropped)",
         exit_counters.get("dropped") == 871951 and exit_counters.get("received") == 2247221,
         exit_counters),
    ]
    failed = 0
    for name, ok, detail in checks:
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
        if not ok:
            failed += 1
            print(f"     {detail}")
    print(f"{len(checks) - failed} of {len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
