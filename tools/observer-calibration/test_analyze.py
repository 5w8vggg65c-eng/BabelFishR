"""Offline regressions for analyze.py, on synthetic observer records only.

usage: python3 test_analyze.py

No tracing, no network, no privilege: each case writes a small synthetic
run (timeline, DTrace records, capture, fallback, process table, control
printouts) to a temporary directory, runs analyze.py on it and checks the
verdicts. The cases: full-width ports including 40002 and 5353; two ports
sharing a low byte, in a full trace and in a low-byte-only trace; a call to
the wrong port; the intended destination reached from an unrelated pid; the
Python child that re-executes as "Python" (and its fallback line); a
low-byte-only trace like calibration run 1, which must stay PARTIAL; and the
evidence checks (archived vs analysed, an earlier analysis's count, a
missing drain record).
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
B = 1800000000.0
WINDOWS = [("positive-child", 10), ("silent-child", 20), ("ipv6-child", 30), ("mcast", 40),
           ("ipv6-hardened", 50), ("ipv6-python", 60), ("outage-ipv4", 80), ("positive-after", 100)]
V6 = "2001:0db8:0000:0000:0000:0000:0000:0001"
SHELL = 50


def ns(t):
    return int((B + t) * 1e9)


class Run:
    def __init__(self, width="full"):
        self.width, self.dtrace, self.packets, self.fs, self.procs = width, ["READY t=%d" % ns(0)], [], [], []
        self.tid = 1000

    def exec(self, t, pid, ppid, name):
        self.dtrace.append(f"EXEC t={ns(t)} pid={pid} ppid={ppid} name={name}")

    def call(self, t, kind, pid, ppid, name, fam, addr, port, errno):
        self.tid += 1
        ports = (f"port={port} ph={port >> 8} pl={port & 0xff}" if self.width == "full"
                 else f"port={port & 0xff}")
        self.dtrace.append(f"{kind} t={ns(t)} pid={pid} ppid={ppid} tid={self.tid} name={name} "
                           f"fd=3 fam={fam} {ports} addr={addr}")
        self.dtrace.append(f"RET t={ns(t + 0.0001)} pid={pid} tid={self.tid} call={kind.lower()} "
                           f"ret={-1 if errno else 0} errno={errno}")
        tod = dt.datetime.fromtimestamp(B + t, dt.timezone.utc).strftime("%H:%M:%S.%f")
        self.fs.append(f"{tod}  {kind.lower():20s} F=3   [{errno:3d}]   0.000100   {name}.{self.tid}")
        return self.tid

    def packet(self, t, pid, name, dst, port):
        self.packets.append(f"{B + t:.6f} (en0, proc {name}:{pid}, svc BE, out, so) IP "
                            f"10.0.0.2.5{pid % 1000:03d} > {dst}.{port}: Flags [S], length 0")

    def standard(self, skip=()):
        """Every control as it should be seen, except those named in skip."""
        if "positive-child" not in skip:
            self.exec(10.1, 100, SHELL, "bfrcal-ctl"); self.exec(10.2, 101, 100, "bfrcal-child")
            self.call(10.3, "CONNECT", 101, 100, "bfrcal-child", 2, "93.184.215.14", 80, 36)
            self.packet(10.31, 101, "bfrcal-child", "93.184.215.14", 80)
        if "silent-child" not in skip:
            self.exec(20.1, 102, SHELL, "bfrcal-ctl"); self.exec(20.2, 103, 102, "bfrcal-quiet")
        if "ipv6-child" not in skip:
            self.exec(30.1, 104, SHELL, "bfrcal-ctl"); self.exec(30.2, 105, 104, "bfrcal-child")
            self.call(30.3, "CONNECT", 105, 104, "bfrcal-child", 30, V6, 40002, 65)
            self.procs.append(f"{B + 30.25:.3f} 105 104 /x/bfrcal-child")
        if "mcast" not in skip:
            self.exec(40.1, 106, SHELL, "bfrcal-ctl")
            self.call(40.3, "SENDTO", 106, SHELL, "bfrcal-ctl", 2, "224.0.0.251", 5353, 65)
        if "ipv6-hardened" not in skip:
            self.exec(50.1, 107, SHELL, "bfrcal-ctl"); self.exec(50.2, 108, 107, "bfrcal-hard")
            self.call(50.3, "CONNECT", 108, 107, "bfrcal-hard", 30, V6, 40006, 65)
        if "ipv6-python" not in skip:
            self.exec(60.1, 109, SHELL, "bfrcal-ctl")
            self.exec(60.2, 110, 109, "python3.12"); self.exec(60.3, 110, 109, "Python")
            self.call(60.4, "CONNECT", 110, 109, "Python", 30, V6, 40008, 65)
        if "outage-ipv4" not in skip:
            self.exec(80.1, 111, SHELL, "bfrcal-other"); self.exec(80.15, 112, SHELL, "bfrcal-ctl")
            self.exec(80.2, 113, 112, "bfrcal-child")
            self.call(80.3, "CONNECT", 111, SHELL, "bfrcal-other", 2, "192.0.2.1", 40005, 51)
            self.call(80.31, "CONNECT", 113, 112, "bfrcal-child", 2, "192.0.2.1", 40003, 51)
        if "positive-after" not in skip:
            self.exec(100.1, 114, SHELL, "bfrcal-ctl"); self.exec(100.2, 115, 114, "bfrcal-child")
            self.call(100.3, "CONNECT", 115, 114, "bfrcal-child", 2, "93.184.215.14", 80, 36)
            self.packet(100.31, 115, "bfrcal-child", "93.184.215.14", 80)
        return self

    def analyse(self, tmp, archived=None, prior=None, drain=True):
        ev, raw = pathlib.Path(tmp, "evidence"), pathlib.Path(tmp, "raw")
        ev.mkdir(); raw.mkdir()
        marks = [(1, "observers-started")]
        for name, start in WINDOWS:
            marks += [(start, f"ctl-{name}-start"), (start + 5, f"ctl-{name}-end")]
        (ev / "timeline.tsv").write_text("".join(f"{B + t:.6f}\t{l}\n" for t, l in sorted(marks)))
        (ev / "environment.txt").write_text("System Integrity Protection status: disabled.\n"
                                            "timezone: +0000\n")
        trace = "\n".join(self.dtrace) + "\n"
        (raw / "dtrace.out").write_text(trace)
        (ev / "dtrace.out").write_text(archived if archived is not None else trace)
        if drain:
            (ev / "observer-drain.txt").write_text("dtrace: exited (drained)\n")
        if prior is not None:
            (ev / "calibration.json").write_text(json.dumps({"observer": {"records": prior}}))
        (raw / "packets.txt").write_text("\n".join(self.packets) + "\n")
        (raw / "fs_usage.out").write_text("\n".join(self.fs) + "\n")
        (raw / "procs.log").write_text("\n".join(self.procs) + "\n")
        stats, count = "", 100
        for name, start in WINDOWS:
            for side, at in (("before", start + 0.05), ("after", start + 4)):
                stats += (f"STATS-REQUEST {B + at:.6f} {name}-{side}\ntcpdump: {count} packets "
                          f"captured, {count} packets received by filter, 0 packets dropped by kernel\n")
                count += 10
        (raw / "tcpdump.err").write_text(stats)
        subprocess.run([sys.executable, "-I", str(HERE / "analyze.py"), str(ev), str(raw)],
                       check=True, stdout=subprocess.DEVNULL)
        summary = json.loads((ev / "calibration.json").read_text())
        summary["by"] = {r["control"]: r for r in summary["controls"]}
        return summary


def case(name, run, checks, **kw):
    with tempfile.TemporaryDirectory() as tmp:
        s = run.analyse(tmp, **kw)
    failed = []
    try:
        for label, ok in checks(s):
            if not ok:
                failed.append(label)
    except (KeyError, IndexError, TypeError) as exc:      # a field the analysis did not produce
        failed.append(f"missing or malformed result: {exc!r}")
    print(f"{'ok  ' if not failed else 'FAIL'} {name}" + "".join(f"\n     failed: {f}" for f in failed))
    if failed:
        print("     verdicts:", {k: v.get("verdict") for k, v in s["by"].items()})
    return not failed


def v(s, control):
    return s["by"][control]["verdict"]


def main() -> int:
    results = []

    results.append(case("full-width trace: every control attributed, ports 40002 and 5353 exact",
        Run().standard(), lambda s: [
            ("all attributed", all(v(s, c).startswith("ATTRIBUTED") for c in s["by"])),
            ("40002", s["by"]["ipv6-child"]["intended_call"]["dest"] == "2001:db8::1:40002"),
            ("5353", s["by"]["mcast"]["intended_call"]["dest"] == "224.0.0.251:5353"),
            ("unrelated origin's parent is the shell", s["by"]["outage-ipv4/unrelated"]
             ["origin_parent_from_kernel"] == SHELL),
            ("no evidence problems", s["evidence_integrity"]["problems"] == []),
            ("SIP state reported", s["sip"].endswith("disabled."))]))

    results.append(case("Python child followed through its re-exec, fallback joined by thread id",
        Run().standard(), lambda s: [
            ("attributed", v(s, "ipv6-python").startswith("ATTRIBUTED")),
            ("exec chain", s["by"]["ipv6-python"]["origin_exec_names"] == ["python3.12", "Python"]),
            ("fallback by tid", s["by"]["ipv6-python"]["fallback_join"] == "thread id"),
            ("fallback spelling", any("Python." in r for r in s["by"]["ipv6-python"]["fallback_records"]))]))

    shared = Run().standard(skip=("ipv6-child",))
    shared.exec(30.1, 104, SHELL, "bfrcal-ctl"); shared.exec(30.2, 105, 104, "bfrcal-child")
    shared.call(30.25, "CONNECT", 105, 104, "bfrcal-child", 30, V6, 39746, 65)   # 0x9B42
    shared.call(30.3, "CONNECT", 105, 104, "bfrcal-child", 30, V6, 40002, 65)    # 0x9C42
    results.append(case("two ports sharing a low byte, full trace: the exact port wins, the other is listed",
        shared, lambda s: [
            ("attributed", v(s, "ipv6-child").startswith("ATTRIBUTED")),
            ("exact match", s["by"]["ipv6-child"]["intended_call"]["dest"] == "2001:db8::1:40002"),
            ("other listed", [c["dest"] for c in s["by"]["ipv6-child"]["calls_to_other_destinations"]]
             == ["2001:db8::1:39746"])]))

    old_shared = Run(width="low-byte").standard(skip=("ipv6-child",))
    old_shared.exec(30.1, 104, SHELL, "bfrcal-ctl"); old_shared.exec(30.2, 105, 104, "bfrcal-child")
    old_shared.call(30.25, "CONNECT", 105, 104, "bfrcal-child", 30, V6, 39746, 65)
    old_shared.call(30.3, "CONNECT", 105, 104, "bfrcal-child", 30, V6, 40002, 65)
    results.append(case("two ports sharing a low byte, low-byte trace: PARTIAL and AMBIGUOUS",
        old_shared, lambda s: [
            ("ambiguous", v(s, "ipv6-child").startswith("PARTIAL and AMBIGUOUS: 2")),
            ("no intended call chosen", s["by"]["ipv6-child"]["intended_call"] is None)]))

    wrong = Run().standard(skip=("ipv6-child",))
    wrong.exec(30.1, 104, SHELL, "bfrcal-ctl"); wrong.exec(30.2, 105, 104, "bfrcal-child")
    wrong.call(30.3, "CONNECT", 105, 104, "bfrcal-child", 30, V6, 40012, 65)
    results.append(case("wrong port: not attributed, the call is listed",
        wrong, lambda s: [
            ("not seen", v(s, "ipv6-child").startswith("NOT SEEN to the intended destination (1 calls elsewhere")),
            ("listed", s["by"]["ipv6-child"]["calls_to_other_destinations"][0]["dest"] == "2001:db8::1:40012")]))

    stray = Run().standard(skip=("ipv6-child",))
    stray.exec(30.1, 104, SHELL, "bfrcal-ctl"); stray.exec(30.2, 105, 104, "bfrcal-child")
    stray.exec(30.22, 777, SHELL, "bfrcal-mark")
    stray.call(30.3, "CONNECT", 777, SHELL, "bfrcal-mark", 30, V6, 40002, 65)
    results.append(case("intended destination from an unrelated pid: not credited to the child",
        stray, lambda s: [
            ("not seen", v(s, "ipv6-child").startswith("NOT SEEN")),
            ("other pid visible", "also seen from pids [777]" in v(s, "ipv6-child"))]))

    results.append(case("low-byte-only trace (like calibration run 1): PARTIAL, never attributed",
        Run(width="low-byte").standard(), lambda s: [
            ("ipv6 partial", v(s, "ipv6-child").startswith("PARTIAL (port low byte only)")),
            ("mcast partial", v(s, "mcast").startswith("PARTIAL (port low byte only)")),
            ("positive partial too", v(s, "positive-child").startswith("PARTIAL (port low byte only)")),
            ("silent child unaffected", v(s, "silent-child").startswith("ATTRIBUTED")),
            ("nothing attributed with a port", not any(
                v(s, c).startswith("ATTRIBUTED") for c in s["by"] if c != "silent-child")),
            ("width reported", s["observer"]["port_width"] == ["low-byte"])]))

    results.append(case("evidence checks: archived differs, earlier count differs",
        Run().standard(), lambda s: [
            ("archived vs analysed", any("differs from the one analysed" in p
                                         for p in s["evidence_integrity"]["problems"])),
            ("earlier count", any("an earlier analysis counted 9999" in p
                                  for p in s["evidence_integrity"]["problems"]))],
        archived="READY t=1\n", prior=9999))

    results.append(case("evidence checks: a missing drain record is reported",
        Run().standard(), lambda s: [
            ("drain", any("no observer-drain record" in p for p in s["evidence_integrity"]["problems"]))],
        drain=False))

    passed = sum(results)
    print(f"{passed} of {len(results)} cases passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
