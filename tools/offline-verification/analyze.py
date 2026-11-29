"""Summarise the offline verification evidence.

usage: python3 analyze.py EVIDENCE_DIR RAW_DIR

Reads the raw observations (pktap capture with process metadata, the
mDNSResponder log, the process table) and the run's own records
(timeline.tsv, app-pids.txt, calibration and CLI outputs), and writes into
EVIDENCE_DIR:

- summary.md / summary.json: the calibration table (expected event, the
  process the observer attributed it to, what it could not see) and, per
  phase, what the packaged app and its helpers sent;
- packets-of-interest.txt / dns-of-interest.txt: only the lines that concern
  the test's own processes (the control, its child, dns-sd, BabelFishR and
  its descendants) and the run's marker datagrams. Other processes on the
  runner appear only as packet counts by process name.
"""

from __future__ import annotations

import collections
import datetime as dt
import json
import pathlib
import re
import sys

EVID = pathlib.Path(sys.argv[1])
RAW = pathlib.Path(sys.argv[2])

PROC = re.compile(r"(?<![a-z])proc ([^:,()]+):(\d+)")
EPROC = re.compile(r"\beproc ([^:,()]+):(\d+)")
FLOW = re.compile(r"\bIP6? (\S+)\.(\d+) > (\S+?)\.(\d+):")
CLIENT = [re.compile(p) for p in (
    r"client pid:\s*(\d+)\s*\(([^)]+)\)",
    r"PID\[(\d+)\]\(([^)]+)\)",
    r"\bpid:\s*(\d+)\s*\(([^)]+)\)",
    r"\[(?:R|Q)\d+\][^()]*\((\d+)\)\s*([A-Za-z][\w.-]+)?")]
LOGTIME = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)([+-]\d{4})")
CONTROL_NAMES = ("bfrcal-ctl", "bfrcal-child", "bfrcal-mark", "dns-sd")


def lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            yield from handle
    except FileNotFoundError:
        return


# --- the run's own record ------------------------------------------------------
marks = []
for line in lines(EVID / "timeline.tsv"):
    when, _, label = line.rstrip("\n").partition("\t")
    try:
        marks.append((float(when), label))
    except ValueError:
        # Not "TIME<TAB>label": the rest of the previous label (run 11 wrote
        # a label with a newline in it). Keep it with that mark.
        if marks and line.strip():
            marks[-1] = (marks[-1][0], marks[-1][1] + "; " + line.strip())
marks.sort()

app_pids = set()
for line in lines(EVID / "app-pids.txt"):
    if line.split():
        app_pids.add(int(line.split()[0]))

# Descendants of the app (its helpers), and anything run from the bundle.
parents, comms = {}, {}
for line in lines(RAW / "procs.log"):
    parts = line.split(None, 3)
    if len(parts) == 4 and parts[1].isdigit() and parts[2].isdigit():
        pid, ppid = int(parts[1]), int(parts[2])
        parents.setdefault(pid, ppid)
        comms.setdefault(pid, parts[3].strip())
grew = True
while grew:
    before = len(app_pids)
    app_pids |= {p for p, pp in parents.items() if pp in app_pids}
    app_pids |= {p for p, c in comms.items() if "/BabelFishR.app/" in c}
    grew = len(app_pids) != before
helpers = {p: comms.get(p, "?") for p in sorted(app_pids)}

control_pids = set()
for path in sorted(EVID.glob("calibration-*.txt")) + sorted(EVID.glob("outage-*.txt")):
    text = path.read_text(errors="replace")
    control_pids |= {int(p) for p in re.findall(r"bfrcal-\w+\[(\d+)\]", text)}
    control_pids |= {int(p) for p in re.findall(r"spawned \S+ as (\d+)", text)}


def phase_at(when):
    """The latest scenario or calibration mark at or before *when*."""
    label = "before observers"
    for t, name in marks:
        if t > when:
            break
        if not name.startswith(("cli-", "gui-")):
            label = name
    return label


def mark_time(prefix):
    return next((t for t, name in marks if name.startswith(prefix)), None)


#: Phases in which the packaged app may use the network (Online / Setup).
ONLINE = ("S3-predownload-start", "S5-start", "S5-install-chosen", "S5-predownload-active",
          "S5-switch-offline-chosen", "S5-setup-failed", "S5-download-NOT-started")
TRANSITION = ("S5-switch-offline-clicked",)


S5_SWITCHED = any(name.startswith("S5-offline-saved") for _, name in marks)


def expectation(phase):
    if phase.startswith("S5-") and not S5_SWITCHED and not phase.startswith(TRANSITION):
        return "online (S5 made no switch to Offline)"
    if phase.startswith(ONLINE):
        return "online (pre-switch)"
    if phase.startswith(TRANSITION):
        return "switching (download being cancelled)"
    if phase.startswith(("cal-", "calibration", "observers", "before")):
        return "calibration"
    return "offline: none expected"


#: Windows in which the control process makes its synthetic attempts: the
#: calibration, and the control's attempts around the network outage.
PROBES = ("cal-", "S6-control-")

# --- packets -----------------------------------------------------------------------
def actor(name, pid):
    if pid in app_pids or name.startswith("BabelFishR"):
        return "app"
    if pid in control_pids or name.startswith(CONTROL_NAMES):
        return "control"
    return ""


app_packets = collections.defaultdict(list)       # phase -> [summary]
other_counts = collections.defaultdict(collections.Counter)
calibration_packets = collections.defaultdict(list)
total = 0
first_t = last_t = None
interest = open(EVID / "packets-of-interest.txt", "w", encoding="utf-8")
for line in lines(RAW / "packets.txt"):
    head = line.split(" ", 1)[0]
    try:
        when = float(head)
    except ValueError:
        continue
    total += 1
    first_t = first_t if first_t is not None else when
    last_t = when
    proc = PROC.search(line)
    eproc = EPROC.search(line)
    pname, ppid = (proc.group(1), int(proc.group(2))) if proc else ("?", -1)
    ename, epid = (eproc.group(1), int(eproc.group(2))) if eproc else ("", -1)
    who = actor(pname, ppid) or actor(ename, epid)
    flow = FLOW.search(line)
    outbound = " out" in line.split(")", 1)[0]
    # The far end: where an outgoing packet goes, where an incoming one came from.
    dst = ("?" if not flow else f"{flow.group(3)}:{flow.group(4)}" if outbound
           else f"{flow.group(1)}:{flow.group(2)}")
    src_port = flow.group(2) if flow else "?"
    phase = phase_at(when)
    if who:
        interest.write(line)
        entry = {"t": round(when, 3), "proc": f"{pname}:{ppid}",
                 "eproc": f"{ename}:{epid}" if ename else "", "dst": dst,
                 "out": outbound}
        if who == "app":
            app_packets[phase].append(entry)
        if phase.startswith(PROBES):
            calibration_packets[phase.split(" ")[0]].append(entry)
    else:
        other_counts[phase][pname] += 1
        if phase.startswith(PROBES) and flow and ("53" in (src_port, flow.group(4))
                                                  or "5353" in (src_port, flow.group(4))):
            # Name service traffic during a calibration attempt, whoever sent
            # it: shows where the system resolver's packets are attributed.
            calibration_packets[phase.split(" ")[0]].append(
                {"t": round(when, 3), "proc": f"{pname}:{ppid}",
                 "eproc": f"{ename}:{epid}" if ename else "", "dst": dst,
                 "resolver": True})
interest.close()

# --- mDNSResponder: which client asked ---------------------------------------
dns_app = collections.defaultdict(list)
dns_cal = collections.defaultdict(list)
dns_interest = open(EVID / "dns-of-interest.txt", "w", encoding="utf-8")
dns_lines = 0
for line in lines(RAW / "mdns.log"):
    stamp = LOGTIME.match(line)
    if not stamp:
        continue
    dns_lines += 1
    when = dt.datetime.strptime(stamp.group(1) + stamp.group(2),
                                "%Y-%m-%d %H:%M:%S.%f%z").timestamp()
    clients = []
    for pattern in CLIENT:
        for found in pattern.finditer(line):
            clients.append((int(found.group(1)), (found.group(2) or "").strip()))
    named = [c for c in clients if actor(c[1], c[0])] or \
        [(-1, n) for n in CONTROL_NAMES + ("BabelFishR",) if n in line]
    if not named:
        continue
    dns_interest.write(line)
    phase = phase_at(when)
    for pid, name in named:
        item = {"t": round(when, 3), "client": f"{name}:{pid}", "line": line.strip()[:240]}
        if actor(name, pid) == "app":
            dns_app[phase].append(item)
        elif phase.startswith(PROBES):
            dns_cal[phase.split(" ")[0]].append(item)
dns_interest.close()

# --- calibration verdicts -------------------------------------------------------
EXPECTED = {
    "dns-resolves": ("DNS lookup of example.com by bfrcal-ctl (succeeds)", "bfrcal-ctl", "dns"),
    "dns-nxdomain": ("DNS lookup of a name that does not exist, by bfrcal-ctl (fails)",
                     "bfrcal-ctl", "dns"),
    "tcp-connects": ("TCP to example.com:80 and HTTP HEAD by bfrcal-ctl (succeeds)",
                     "bfrcal-ctl", "packet"),
    "tcp-unanswered-by-child": ("TCP SYN to 192.0.2.1:9 by the child bfrcal-child "
                                "(never answered: fails)", "bfrcal-child", "packet"),
    "udp-by-child": ("UDP datagram to 192.0.2.1:9 by bfrcal-child", "bfrcal-child", "packet"),
    "dns-by-child": ("DNS lookup of example.org by bfrcal-child", "bfrcal-child", "dns"),
    "mdns-query": ("mDNS query to 224.0.0.251:5353 sent by bfrcal-ctl itself",
                   "bfrcal-ctl", "packet"),
    "tcp6-direct-by-child": ("TCP to the IPv6 documentation address 2001:db8::1 by "
                             "bfrcal-child (no IPv6 route expected: fails before a packet)",
                             "bfrcal-child", "packet"),
    "bonjour-register-by-child": ("Bonjour registration by dns-sd (child of bfrcal-ctl): "
                                  "announced by mDNSResponder", "dns-sd", "dns"),
}
OUTAGE = {
    "before": "DNS and TCP to example.com by bfrcal-ctl, the network up (succeeds)",
    "during": "DNS and TCP to example.com by bfrcal-ctl, and TCP straight to 192.0.2.1 "
              "by bfrcal-child, the interface down (fail before a packet)",
    "after": "DNS and TCP to example.com by bfrcal-ctl, the network back (succeeds)",
}
calibration = []
for t, name in marks:
    match = re.match(r"cal-(\d+)-start (\S+)", name)
    outage = re.match(r"S6-control-(\S+)-start$", name)
    if match:
        key, what = f"cal-{match.group(1)}-start", match.group(2)
        expected, process, kind = EXPECTED.get(what, (what, "bfrcal", ""))
        output = EVID / f"calibration-{match.group(1)}-{what}.txt"
    elif outage:
        key, what = name, "outage-" + outage.group(1)
        expected = OUTAGE[outage.group(1).split("-")[0]]
        process = "bfrcal-ctl"
        output = EVID / f"outage-{outage.group(1)}-tcp.txt"
    else:
        continue
    packets = calibration_packets.get(key, [])
    own = [p for p in packets if p["proc"].startswith(process) or
           p["eproc"].startswith(process)]
    resolver = sorted({p["proc"].split(":")[0] + (f" (eproc {p['eproc']})" if p["eproc"] else "")
                       for p in packets if p.get("resolver")})
    clients = sorted({d["client"] for d in dns_cal.get(key, [])})
    result = output.read_text(errors="replace").strip().splitlines() if output.exists() else []
    if outage:
        dns_out = EVID / f"outage-{outage.group(1)}-dns.txt"
        direct = EVID / f"outage-{outage.group(1)}-direct.txt"
        if dns_out.exists():
            result = dns_out.read_text(errors="replace").strip().splitlines()[:1] + result
        if direct.exists():
            result = result[:2] + [l for l in direct.read_text(errors="replace").splitlines()
                                   if "tcp " in l][:1]
    attributed_packets = sorted({f"{p['proc']} eproc {p['eproc'] or '-'} -> {p['dst']}"
                                 for p in own})[:6]
    calibration.append({
        "attempt": what, "expected": expected, "expected_process": process,
        "control_output": result[:3],
        "packets_attributed_to_expected_process": len(own),
        "packet_examples": attributed_packets,
        "resolver_packets_attributed_to": resolver,
        "resolver_log_clients": clients,
        "attributable": bool(own) or any(c.startswith(process) for c in clients),
        "via": ("packet metadata" if own else "") +
               (" + resolver log" if any(c.startswith(process) for c in clients) else ""),
    })

# --- per phase -----------------------------------------------------------------
phases = []
seen = set()
for _, name in marks:
    if name.startswith(("cli-", "gui-")) or name in seen:
        continue
    seen.add(name)
    packets = app_packets.get(name, [])
    dns = dns_app.get(name, [])
    phases.append({
        "phase": name, "expectation": expectation(name),
        "app_packets": len(packets),
        "app_packet_destinations": collections.Counter(p["dst"] for p in packets).most_common(8),
        "app_dns_requests": len(dns),
        "app_dns_examples": [d["line"] for d in dns[:3]],
        "other_processes_packets": dict(other_counts.get(name, collections.Counter()).most_common(6)),
    })

offline_violations = [p for p in phases if p["expectation"].startswith("offline")
                      and (p["app_packets"] or p["app_dns_requests"])]
switch_clicked = mark_time("S5-switch-offline-clicked")
saved = mark_time("S5-offline-saved")
transition_packets = app_packets.get(next((n for _, n in marks
                                           if n.startswith("S5-switch-offline-clicked")), ""), [])
last_transition = max((p["t"] for p in transition_packets), default=None)

ui = {}
for path in sorted(EVID.glob("ui-*.txt")):
    text = path.read_text(errors="replace").strip().splitlines()
    ui[path.stem] = [line for line in text if line][:2] + [text[-1]] if text else []
cli = {}
for path in sorted(EVID.glob("cli-*.txt")):
    text = path.read_text(errors="replace").splitlines()
    cli[path.stem] = [line for line in text if re.search(
        r"exit status|transmission\(s\) detected|transcribed|Wrote|FAIL|ok:|error", line,
        re.I)][-6:]

summary = {
    "observer": {"packets_captured": total, "first": first_t, "last": last_t,
                 "resolver_log_lines": dns_lines},
    "app_processes": {str(k): v for k, v in helpers.items()},
    "calibration": calibration,
    "phases": phases,
    "offline_violations": offline_violations,
    "switch": {"clicked": switch_clicked, "saved": saved,
               "app_packets_while_switching": len(transition_packets),
               "last_app_packet_while_switching": last_transition},
    "ui": ui, "cli": cli,
}
(EVID / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

out = ["# Packaged Offline Field Use verification - evidence summary", ""]
out.append(f"Packets captured with process metadata: {total}; mDNSResponder log lines: "
           f"{dns_lines}.")
out += ["", "## Calibration (synthetic control traffic)", "",
        "| attempt | expected | control said | attributed to expected process | via | resolver packets shown as | resolver log clients |",
        "|---|---|---|---|---|---|---|"]
for row in calibration:
    said = " / ".join(line.split("] ", 1)[-1] for line in row["control_output"]
                      if not line.startswith("exit status"))
    out.append(f"| {row['attempt']} | {row['expected']} | {said or '-'} | "
               f"{'yes' if row['attributable'] else 'NO'} ({row['packets_attributed_to_expected_process']} pkts) | "
               f"{row['via'] or '-'} | {', '.join(row['resolver_packets_attributed_to']) or '-'} | "
               f"{', '.join(row['resolver_log_clients']) or '-'} |")
out += ["", "## Packaged app, per phase", "",
        "| phase | expectation | app packets | app DNS requests | top app destinations |",
        "|---|---|---|---|---|"]
for row in phases:
    out.append(f"| {row['phase'].replace('|', '/')} | {row['expectation']} | {row['app_packets']} | "
               f"{row['app_dns_requests']} | "
               f"{', '.join(f'{d} ({n})' for d, n in row['app_packet_destinations']) or '-'} |")
out += ["", f"Offline phases with app traffic: {len(offline_violations)}",
        f"Switch clicked at {switch_clicked}, saved at {saved}; app packets while "
        f"switching: {len(transition_packets)}, last at {last_transition}", "",
        "## App processes (the executables started and their descendants)", ""]
out += [f"- {pid}: {comm}" for pid, comm in helpers.items()]
out += ["", "## Accessibility (UI) steps", ""]
out += [f"- {k}: {' / '.join(v)}" for k, v in ui.items()]
out += ["", "## Packaged CLI steps", ""]
out += [f"- {k}: {' / '.join(v)}" for k, v in cli.items()]
(EVID / "summary.md").write_text("\n".join(out) + "\n", encoding="utf-8")
print("\n".join(out))
