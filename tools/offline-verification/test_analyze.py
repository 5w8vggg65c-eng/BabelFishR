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

Synthetic packaged runs then check the syscall observer's use: S5's
boundary at the settings write; a post-write FIN/ACK on a pre-switch flow is
a teardown, a new SYN is a violation; an app attempt that fails before a
packet in an offline phase is a violation; the silent child and the outage
control (with its unrelated origin) are attributed; the archived trace must
equal the analysed one and be drained; SIP is reported as found.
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
    checks += synthetic_checks()
    failed = 0
    for name, ok, detail in checks:
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
        if not ok:
            failed += 1
            print(f"     {detail}")
    print(f"{len(checks) - failed} of {len(checks)} checks passed")
    return 1 if failed else 0


# --- synthetic packaged runs with the syscall observer -------------------------------
B = 1800000000.0
V6 = "2001:0db8:0000:0000:0000:0000:0000:0001"
WRITE = B + 60.5


def ns(t):
    return int((B + t) * 1e9)


def synthetic(tmp, offline_attempt=False, post_write_syn=False, archived="same", drain=True):
    """A small packaged run: calibration's silent child, an online app
    connection in S5 that the app closes across the settings write, and the
    S6 outage control with an unrelated origin. Variants plant an offline
    pre-packet attempt, a post-write SYN, or an evidence problem."""
    ev, raw = tmp / "evidence", tmp / "raw"
    ev.mkdir()
    raw.mkdir()
    marks = [(0, "observers-started"), (1, "calibration-start (the runner's network is up)"),
             (2, "cal-1-start silent-child"), (6, "cal-1-end silent-child"), (7, "calibration-end"),
             (10, "S5-start window in Online / Setup"), (20, "S5-install-chosen (Large v3, pointer)"),
             (59, "S5-switch-offline-clicked (Offline Field Use requested)"),
             (60.8, f"S5-offline-saved (took effect: settings written at {WRITE:.6f})"),
             (70, "S5-end (window left running)"),
             (80, "S6-start network loss and return: the S5 app and profile, in Offline Field Use"),
             (81, "S6-network-down en0"), (82, "S6-control-during-1-start"),
             (86, "S6-control-during-1-end"), (90, "S6-network-up en0"), (95, "S6-end"),
             (100, "observers-stopping")]
    (ev / "timeline.tsv").write_text("".join(f"{B + t:.6f}\t{l}\n" for t, l in marks))
    (ev / "app-pids.txt").write_text("500 gui-s5 /x/profiles/switching\n")
    (ev / "environment.txt").write_text("System Integrity Protection status: disabled.\n")
    d = [f"READY t={ns(-1)}",
         f"EXEC t={ns(2.1)} pid=900 ppid=50 name=bfrcal-ctl",
         f"EXEC t={ns(2.2)} pid=901 ppid=900 name=bfrcal-quiet",
         f"EXEC t={ns(10.5)} pid=500 ppid=50 name=BabelFishR",
         f"CONNECT t={ns(21)} pid=500 ppid=50 tid=1 name=BabelFishR fd=3 fam=2 port=443 ph=1 pl=187 addr=3.170.185.33",
         f"RET t={ns(21.001)} pid=500 tid=1 call=connect ret=-1 errno=36",
         f"EXEC t={ns(82.1)} pid=910 ppid=50 name=bfrcal-ctl",
         f"EXEC t={ns(82.2)} pid=912 ppid=50 name=bfrcal-other",
         f"EXEC t={ns(82.3)} pid=911 ppid=910 name=bfrcal-child",
         f"CONNECT t={ns(82.4)} pid=912 ppid=50 tid=2 name=bfrcal-other fd=3 fam=2 port=40005 ph=156 pl=69 addr=192.0.2.1",
         f"RET t={ns(82.401)} pid=912 tid=2 call=connect ret=-1 errno=51",
         f"CONNECT t={ns(82.5)} pid=911 ppid=910 tid=3 name=bfrcal-child fd=3 fam=2 port=9 ph=0 pl=9 addr=192.0.2.1",
         f"RET t={ns(82.501)} pid=911 tid=3 call=connect ret=-1 errno=51"]
    if offline_attempt:
        d += [f"CONNECT t={ns(83)} pid=500 ppid=50 tid=4 name=BabelFishR fd=4 fam=30 port=443 ph=1 pl=187 addr={V6}",
              f"RET t={ns(83.001)} pid=500 tid=4 call=connect ret=-1 errno=65"]
    d.append(f"EXIT t={ns(101)} pid=1 ppid=0 name=late")
    trace = "\n".join(d) + "\n"
    (raw / "dtrace.out").write_text(trace)
    if archived == "same":
        (ev / "dtrace.out").write_text(trace)
    elif archived == "different":
        (ev / "dtrace.out").write_text(trace.split("\n", 3)[0] + "\n")
    if drain:
        (ev / "observer-drain.txt").write_text("dtrace: exited (drained)\ntcpdump: exited (drained)\n")

    def pkt(t, out, flags, length=0, sport=49227, dst="3.170.185.33.443"):
        if out:
            return (f"{B + t:.6f} (en0, proc BabelFishR:500, svc BE, out, so) IP "
                    f"192.168.64.15.{sport} > {dst}: Flags [{flags}], seq 1, win 65535, length {length}")
        return (f"{B + t:.6f} (en0, proc kernel_task:0, eproc BabelFishR:500, svc BE, in, so) IP "
                f"{dst} > 192.168.64.15.{sport}: Flags [{flags}], seq 1, win 65535, length {length}")
    p = [pkt(21.0, True, "SEW"), pkt(21.02, False, "S.E"), pkt(30, False, ".", 1448),
         pkt(60.4, True, "F."), pkt(60.53, False, "F."), pkt(60.55, True, ".")]
    if post_write_syn:
        p.append(pkt(61, True, "S", sport=49300, dst="198.51.100.7.443"))
    (raw / "packets.txt").write_text("\n".join(sorted(p, key=lambda l: float(l.split()[0]))) + "\n")
    (raw / "mdns.log").write_text("")
    (raw / "tcpdump.err").write_text("")
    subprocess.run([sys.executable, "-I", str(HERE / "analyze.py"), str(ev), str(raw)],
                   check=True, stdout=subprocess.DEVNULL)
    return json.loads((ev / "summary.json").read_text(encoding="utf-8"))


def synthetic_checks():
    def run(**kw):
        with tempfile.TemporaryDirectory() as tmp:
            return synthetic(pathlib.Path(tmp), **kw)

    def phase(s, prefix):
        return next(p for p in s["phases"] if p["phase"].startswith(prefix))

    base = run()
    cal = {c["attempt"]: c for c in base["calibration"]}
    saved = phase(base, "S5-offline-saved")
    attempt = run(offline_attempt=True)
    during = phase(attempt, "S6-control-during-1")
    syn = run(post_write_syn=True)
    differs, missing, undrained = run(archived="different"), run(archived="missing"), run(drain=False)
    return [
        ("synthetic: S5 phase starts at the settings write, not the harness mark",
         base["s5_boundary"]["settings_write"] == WRITE, base["s5_boundary"]),
        ("synthetic: post-write FIN/ACK on the pre-switch flow are teardown, not violations",
         saved["app_packet_classes"] == {"teardown": 2} and base["offline_violations"] == []
         and base["offline_packet_teardowns"][0]["packets"] == 2,
         (saved["app_packet_classes"], base["offline_violations"])),
        ("synthetic: the app's online connect is counted in its online phase only",
         phase(base, "S5-install-chosen")["app_syscall_attempts"] == 1, base["syscall_observer"]),
        ("synthetic: an offline pre-packet attempt by the app is a violation",
         during["app_syscall_attempts"] == 1 and during["app_syscall_failed_before_a_packet"] == 1
         and any(p["phase"].startswith("S6-control-during-1") for p in attempt["offline_violations"]),
         during["app_syscall_examples"]),
        ("synthetic: a new SYN after the settings write is a violation",
         any(p["phase"].startswith("S5-offline-saved") and p["app_packet_classes"].get("new-connection")
             for p in syn["offline_violations"]), [p["phase"] for p in syn["offline_violations"]]),
        ("synthetic: silent child attributed by the syscall observer",
         cal["silent-child"]["attributable"] and "no network call" in cal["silent-child"]["via"],
         cal["silent-child"]),
        ("synthetic: outage control attributed, unrelated origin kept separate",
         cal["outage-during-1"]["attributable"] and "syscall observer" in cal["outage-during-1"]["via"]
         and cal["outage-during-1"]["unrelated_origin_separate"] is True, cal["outage-during-1"]),
        ("synthetic: archived trace equal to the analysed one, whole run covered, no problems",
         base["evidence_integrity"]["archived_equals_analysed"]
         and base["evidence_integrity"]["coverage"]["covers_run"]
         and base["evidence_integrity"]["problems"] == [], base["evidence_integrity"]),
        ("synthetic: archived trace differing, missing, or not drained is a problem",
         any("differs" in p for p in differs["evidence_integrity"]["problems"])
         and any("archived dtrace.out is MISSING" in p for p in missing["evidence_integrity"]["problems"])
         and any("no observer-drain record" in p for p in undrained["evidence_integrity"]["problems"]),
         [differs["evidence_integrity"]["problems"], missing["evidence_integrity"]["problems"]]),
        ("synthetic: SIP reported as found", base["sip"].endswith("disabled."), base["sip"]),
    ]


if __name__ == "__main__":
    sys.exit(main())
