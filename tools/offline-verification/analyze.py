"""Summarise the offline verification evidence.

usage: python3 analyze.py EVIDENCE_DIR RAW_DIR [--annotate]

Reads the raw observations (pktap capture with process metadata, the
mDNSResponder log, the process table, tcpdump's own counters) and the run's
own records (timeline.tsv, app-pids.txt, s5-samples.tsv, calibration and CLI
outputs), and writes into EVIDENCE_DIR:

- summary.md / summary.json: the calibration table (expected event, the
  process the observer attributed it to, what it could not see), per phase
  what the packaged app and its helpers sent, the capture's loss per window,
  and S5's switch window (the transfer before the click, its stop, the mode
  taking effect, and the app's traffic after);
- packets-of-interest.txt / dns-of-interest.txt: only the lines that concern
  the test's own processes (the control, its child, dns-sd, curl, BabelFishR
  and its descendants) and the run's marker datagrams. Other processes on
  the runner appear only as packet counts by process name;
- dns-classified.tsv: each of those resolver lines with its operation and
  kind - a new query or registration ("request"), the opening of a client
  connection to the resolver ("connection"), the end of an earlier one
  ("teardown"), or an operation this script does not know ("unknown", always
  listed for review). Only requests count as the app asking for the network;
- s5-critical.txt and capture-loss.txt: the same S5 and loss figures, plain.

--annotate also prints the headline figures as GitHub notices.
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
ANNOTATE = "--annotate" in sys.argv[3:]

PROC = re.compile(r"(?<![a-z])proc ([^:,()]+):(\d+)")
EPROC = re.compile(r"\beproc ([^:,()]+):(\d+)")
FLOW = re.compile(r"\bIP6? (\S+)\.(\d+) > (\S+?)\.(\d+):")
FLAGS = re.compile(r"\bFlags \[([^\]]*)\]")
LENGTH = re.compile(r"\blength (\d+)")
CLIENT = [re.compile(p) for p in (
    r"client pid:\s*(\d+)\s*\(([^)]+)\)",
    r"PID\[(\d+)\]\(([^)]+)\)",
    r"\bpid:\s*(\d+)\s*\(([^)]+)\)",
    r"\[(?:R|Q)\d+\][^()]*\((\d+)\)\s*([A-Za-z][\w.-]+)?")]
LOGTIME = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+)([+-]\d{4})")
CONTROL_NAMES = ("bfrcal-ctl", "bfrcal-child", "bfrcal-mark", "dns-sd", "curl")
#: Marks that bracket the harness's own steps without starting a phase.
PHASELESS = ("cli-", "gui-", "ctl-")


def lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            yield from handle
    except FileNotFoundError:
        return


def utc(t):
    if t is None:
        return "-"
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z"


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
for path in (sorted(EVID.glob("calibration-*.txt")) + sorted(EVID.glob("outage-*.txt"))
             + sorted(EVID.glob("control-*.txt"))):
    text = path.read_text(errors="replace")
    control_pids |= {int(p) for p in re.findall(r"bfrcal-\w+\[(\d+)\]", text)}
    control_pids |= {int(p) for p in re.findall(r"spawned \S+ as (\d+)", text)}


def phase_at(when):
    """The latest scenario or calibration mark at or before *when*."""
    label = "before observers"
    for t, name in marks:
        if t > when:
            break
        if not name.startswith(PHASELESS):
            label = name
    return label


def mark_time(prefix):
    return next((t for t, name in marks if name.startswith(prefix)), None)


def mark_label(prefix):
    return next((name for _, name in marks if name.startswith(prefix)), "")


# Probe windows - a calibration attempt, a control attempt around the outage,
# a control action of the harness ("ctl-") - each from its start mark to its
# end mark. Inside one, the control's packets and resolver lines are its own.
probe_windows = []
for t, name in marks:
    found = (re.match(r"(cal-\d+)-start ", name) or re.match(r"(S6-control-\S+)-start$", name)
             or re.match(r"(ctl-\S+)-start$", name))
    if found:
        end = next((t2 for t2, n2 in marks if t2 >= t and n2.startswith(found.group(1) + "-end")),
                   float("inf"))
        probe_windows.append((t, end, name.split(" ")[0]))


def probe_at(when):
    for start, end, key in probe_windows:
        if start <= when < end:
            return key
    return ""


#: Phases in which the packaged app may use the network (Online / Setup).
ONLINE = ("S3-predownload-start", "S5-start", "S5-install-chosen", "S5-predownload-active",
          "S5-transfer-", "S5-switch-menu-open", "S5-switch-offline-chosen",
          "S5-setup-failed", "S5-download-NOT-started")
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
    near = ("?" if not flow else f"{flow.group(1)}:{flow.group(2)}" if outbound
            else f"{flow.group(3)}:{flow.group(4)}")
    src_port = flow.group(2) if flow else "?"
    phase = phase_at(when)
    probe = probe_at(when)
    if who:
        interest.write(line)
        flags = FLAGS.search(line)
        length = LENGTH.search(line)
        entry = {"t": round(when, 6), "proc": f"{pname}:{ppid}",
                 "eproc": f"{ename}:{epid}" if ename else "", "dst": dst,
                 "out": outbound, "flags": flags.group(1) if flags else "",
                 "len": int(length.group(1)) if length else 0, "flow": f"{near}<>{dst}"}
        if who == "app":
            app_packets[phase].append(entry)
        if probe:
            calibration_packets[probe].append(entry)
    else:
        other_counts[phase][pname] += 1
        if probe and flow and ("53" in (src_port, flow.group(4))
                               or "5353" in (src_port, flow.group(4))):
            # Name service traffic during a calibration attempt, whoever sent
            # it: shows where the system resolver's packets are attributed.
            calibration_packets[probe].append(
                {"t": round(when, 6), "proc": f"{pname}:{ppid}",
                 "eproc": f"{ename}:{epid}" if ename else "", "dst": dst,
                 "resolver": True})
interest.close()
all_app_packets = sorted((p for ps in app_packets.values() for p in ps), key=lambda p: p["t"])

# --- mDNSResponder: which client asked, and for what ---------------------------
RESOLVER_OP = re.compile(r"\[(?P<req>[RQ]\d+)(?:->Q\d+)?\]\s+(?P<op>[A-Za-z_]+)\s+(?P<verb>[A-Za-z]+)")
#: Operations that ask the resolver for something new: a lookup, a browse or
#: resolve, a registration or a record added to one, a port mapping.
REQUEST_OPS = {"queryrecord", "getaddrinfo", "register", "registerrecord", "addrecord",
               "updaterecord", "browse", "resolve", "reconfirmrecord",
               "natportmappingcreate", "enumeratedomains", "sleepkeepalive"}
#: Opening the client's connection to the resolver: not a query by itself.
CONNECTION_OPS = {"createconnection"}


def classify(line):
    """(request id, operation, kind) of one resolver log line."""
    found = RESOLVER_OP.search(line)
    if not found:
        return "", "", "unknown"
    op, verb = found.group("op"), found.group("verb").upper()
    base = op.lower()
    base = base[len("dnsservice"):] if base.startswith("dnsservice") else base
    if verb == "STOP":
        kind = "teardown"
    elif verb == "START" and base in CONNECTION_OPS:
        kind = "connection"
    elif verb == "START" and base in REQUEST_OPS:
        kind = "request"
    else:
        kind = "unknown"
    return found.group("req"), f"{op} {verb}", kind


dns_app = collections.defaultdict(list)            # phase -> [event]
dns_cal = collections.defaultdict(list)
opened = {}                                         # request id -> (t, phase)
dns_interest = open(EVID / "dns-of-interest.txt", "w", encoding="utf-8")
classified = open(EVID / "dns-classified.tsv", "w", encoding="utf-8")
classified.write("utc\tepoch\tphase\tclient\trequest\toperation\tkind\topened\tline\n")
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
    # One event per client per line: "client pid: N (name)" matches two of
    # the patterns, which made run 12 count each lookup twice.
    named = list(dict.fromkeys(named))
    if not named:
        continue
    dns_interest.write(line)
    phase = phase_at(when)
    probe = probe_at(when)
    request, operation, kind = classify(line)
    if kind in ("request", "connection") and request:
        opened.setdefault(request, (when, phase))
    start = opened.get(request) if kind == "teardown" else None
    opened_in = f"{utc(start[0])} in {start[1]}" if start else ""
    for pid, name in named:
        classified.write(f"{utc(when)}\t{when:.6f}\t{phase}\t{name}:{pid}\t{request}\t"
                         f"{operation}\t{kind}\t{opened_in}\t{line.strip()}\n")
        item = {"t": round(when, 6), "client": f"{name}:{pid}", "request": request,
                "operation": operation, "kind": kind, "opened": opened_in,
                "line": line.strip()[:240]}
        if actor(name, pid) == "app":
            dns_app[phase].append(item)
        elif probe:
            dns_cal[probe].append(item)
dns_interest.close()
classified.close()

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
    ctl = re.match(r"ctl-(\S+)-start$", name)
    dns_out = direct = None
    if match:
        key, what = f"cal-{match.group(1)}-start", match.group(2)
        expected, process, kind = EXPECTED.get(what, (what, "bfrcal", ""))
        output = EVID / f"calibration-{match.group(1)}-{what}.txt"
    elif outage:
        key, what = name, "outage-" + outage.group(1)
        expected = OUTAGE[outage.group(1).split("-")[0]]
        process = "bfrcal-ctl"
        output = EVID / f"outage-{outage.group(1)}-tcp.txt"
        dns_out = EVID / f"outage-{outage.group(1)}-dns.txt"
        direct = EVID / f"outage-{outage.group(1)}-direct.txt"
    elif ctl and ctl.group(1).startswith("pace-"):
        key, what = name, ctl.group(1)
        expected = f"HTTPS fetch of 16 MB of the pinned model by curl ({what[5:]})"
        process = "curl"
        output = EVID / f"{what}.txt"
    elif ctl:
        key, what = name, "control-" + ctl.group(1)
        expected = "DNS lookup and TCP to example.com:80 by bfrcal-ctl, in S5's switch window"
        process = "bfrcal-ctl"
        output = EVID / f"control-{ctl.group(1)}-tcp.txt"
        dns_out = EVID / f"control-{ctl.group(1)}-dns.txt"
    else:
        continue
    packets = calibration_packets.get(key, [])
    own = [p for p in packets if p["proc"].startswith(process) or
           p["eproc"].startswith(process)]
    resolver = sorted({p["proc"].split(":")[0] + (f" (eproc {p['eproc']})" if p["eproc"] else "")
                       for p in packets if p.get("resolver")})
    clients = sorted({d["client"] for d in dns_cal.get(key, [])})
    result = output.read_text(errors="replace").strip().splitlines() if output.exists() else []
    if dns_out is not None and dns_out.exists():
        result = dns_out.read_text(errors="replace").strip().splitlines()[:1] + result
    if direct is not None and direct.exists():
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
def is_new_connection(p):
    """An outgoing SYN (not a SYN-ACK): the app opening a connection."""
    return p["out"] and "S" in p["flags"] and "." not in p["flags"]


phases = []
seen = set()
for _, name in marks:
    if name.startswith(PHASELESS) or name in seen:
        continue
    seen.add(name)
    packets = app_packets.get(name, [])
    dns = dns_app.get(name, [])
    by_kind = collections.defaultdict(list)
    for d in dns:
        by_kind[d["kind"]].append(d)
    phases.append({
        "phase": name, "expectation": expectation(name),
        "app_packets": len(packets),
        "app_packets_out": sum(1 for p in packets if p["out"]),
        "app_new_connections": sum(1 for p in packets if is_new_connection(p)),
        "app_packet_destinations": collections.Counter(p["dst"] for p in packets).most_common(8),
        "app_dns_requests": len(by_kind["request"]),
        "app_dns_examples": [d["line"] for d in by_kind["request"][:3]],
        "app_dns_connections": len(by_kind["connection"]),
        "app_dns_teardowns": len(by_kind["teardown"]),
        "app_dns_unknown": len(by_kind["unknown"]),
        "app_dns_other_events": [f"{d['kind']}: {d['line']}" + (f" (opened {d['opened']})"
                                                                 if d["opened"] else "")
                                 for d in (by_kind["teardown"] + by_kind["connection"]
                                           + by_kind["unknown"])[:4]],
        "other_processes_packets": dict(other_counts.get(name, collections.Counter()).most_common(6)),
    })

offline = [p for p in phases if p["expectation"].startswith("offline")]
offline_violations = [p for p in offline if p["app_packets"] or p["app_dns_requests"]]
offline_review = [p for p in offline if p["app_dns_unknown"] or p["app_dns_connections"]]
offline_teardowns = [{"phase": p["phase"], "events": p["app_dns_other_events"]}
                     for p in offline if p["app_dns_teardowns"]]
switch_clicked = mark_time("S5-switch-offline-clicked")
saved = mark_time("S5-offline-saved")
transition_packets = app_packets.get(next((n for _, n in marks
                                           if n.startswith("S5-switch-offline-clicked")), ""), [])
last_transition = max((p["t"] for p in transition_packets), default=None)

# --- capture loss: tcpdump's counters at each loss() request ---------------------
COUNTERS = (("captured", r"(\d+) packets? captured"), ("received", r"(\d+) packets? received by filter"),
            ("dropped", r"(\d+) packets? dropped by kernel"),
            ("ifdropped", r"(\d+) packets? dropped by interface"))
snapshots = []
report = None
for line in lines(RAW / "tcpdump.err"):
    request = re.match(r"STATS-REQUEST (\S+) (.*)", line.strip())
    if request:
        snapshots.append({"label": request.group(2), "t": float(request.group(1))})
        continue
    found = {}
    for key, pattern in COUNTERS:
        hit = re.search(pattern, line)
        if hit:
            found[key] = int(hit.group(1))
    if not found:
        continue
    if "captured" in found or report is None or any(k in report for k in found):
        # A report begins (on one line, or one counter per line). tcpdump
        # answers at once, so it belongs to the latest request if that one is
        # still unanswered; otherwise it is the report printed on stopping.
        report = snapshots[-1] if snapshots and "captured" not in snapshots[-1] \
            and snapshots[-1]["t"] is not None else None
        if report is None:
            report = {"label": "tcpdump exit", "t": None}
            snapshots.append(report)
    report.update(found)
answered = [s for s in snapshots if "received" in s and "dropped" in s]
loss_windows = []
for a, b in zip(answered, answered[1:]):
    loss_windows.append({
        "from": a["label"], "to": b["label"], "from_t": a["t"], "to_t": b["t"],
        "received": b["received"] - a["received"], "dropped": b["dropped"] - a["dropped"],
        "captured": b.get("captured", 0) - a.get("captured", 0)})
critical_loss = next((w for w in loss_windows if w["from"] == "s5-before-switch"
                      and w["to"] == "s5-after-saved"), None)
requested = [s for s in snapshots if s["t"] is not None]


# --- S5: the switch while the transfer runs ---------------------------------------
def load_samples():
    rows = []
    for line in lines(EVID / "s5-samples.tsv"):
        parts = line.rstrip("\n").split("\t")
        try:
            rows.append({"t": float(parts[0]), "bytes": int(parts[1]), "packets": int(parts[2]),
                         "in": int(parts[3]), "out": int(parts[4]), "in_bytes": int(parts[5])})
        except (ValueError, IndexError):
            continue
    return rows


def s5_critical():
    menu = mark_time("S5-switch-menu-open")
    click = switch_clicked
    saved_label = mark_label("S5-offline-saved")
    written = re.search(r"written at ([0-9.]+)", saved_label)
    took_effect = float(written.group(1)) if written else saved
    samples = load_samples()
    result = {
        "reached_click": click is not None,
        "s5_marks": [f"{utc(t)} {n}" for t, n in marks if n.startswith(("S5-", "ctl-pac"))],
        "pacing": [f"{utc(t)} {n}" for t, n in marks if n.startswith("ctl-pacing")],
        "rising_mark": mark_label("S5-transfer-"),
        "samples": len(samples),
    }
    if click is None:
        return result
    upto = [s for s in samples if s["t"] <= click]
    after = [s for s in samples if s["t"] > click]

    def at(t):   # the newest sample at or before t
        older = [s for s in samples if s["t"] <= t]
        return older[-1] if older else None

    steps = [(b["t"], b["bytes"] - a["bytes"]) for a, b in zip(upto, upto[1:])
             if b["bytes"] > a["bytes"]]
    last_sample = upto[-1] if upto else None
    ten = at(click - 10)
    window = [s for s in samples if click - 12 <= s["t"] <= click]
    result.update({
        "menu_requested": menu, "clicked": click, "took_effect": took_effect,
        "saved_mark": saved, "settle_seconds": (round(took_effect - click, 3)
                                                if took_effect else None),
        "model_bytes_at_click": last_sample["bytes"] if last_sample else None,
        "model_bytes_10s_before": ten["bytes"] if ten else None,
        "model_steps_last_10s_before_click": [[round(t, 3), d] for t, d in steps
                                               if t >= click - 10],
        "last_model_step_before_click": round(steps[-1][0], 3) if steps else None,
        "samples_last_12s_before_click": [[round(s["t"], 3), s["bytes"], s["packets"]]
                                          for s in window],
    })
    before3 = [p for p in all_app_packets if click - 3 <= p["t"] < click]
    before10 = [p for p in all_app_packets if click - 10 <= p["t"] < click]
    result["app_packets_3s_before_click"] = {
        "in": sum(1 for p in before3 if not p["out"]),
        "out": sum(1 for p in before3 if p["out"]),
        "in_payload": sum(p["len"] for p in before3 if not p["out"])}
    result["app_packets_10s_before_click"] = {
        "in": sum(1 for p in before10 if not p["out"]),
        "out": sum(1 for p in before10 if p["out"]),
        "in_payload": sum(p["len"] for p in before10 if not p["out"])}
    result["last_app_packet_before_click"] = before10[-1] if before10 else None
    # The transfer's stop: the model bytes' last rise, the app's last packets.
    grow_after = [b["t"] for a, b in zip(([upto[-1]] if upto else []) + after, after)
                  if b["bytes"] > a["bytes"]]
    result["last_model_rise_after_click"] = round(grow_after[-1], 3) if grow_after else None
    result["model_bytes_final"] = samples[-1]["bytes"] if samples else None
    result["samples_after_click"] = len(after)
    post = [p for p in all_app_packets if p["t"] >= click]
    preswitch = {p["flow"] for p in all_app_packets if p["t"] < click}
    data_in = [p for p in post if not p["out"] and p["len"] > 0]
    closes = [p for p in post if p["out"] and ("F" in p["flags"] or "R" in p["flags"])]
    result.update({
        "app_packets_after_click": len(post),
        "last_app_packet_after_click": post[-1] if post else None,
        "last_app_data_in_after_click": data_in[-1] if data_in else None,
        "first_app_close_after_click": closes[0] if closes else None,
        "app_closes_after_click": len(closes),
    })
    if took_effect:
        between = [p for p in post if p["t"] < took_effect]
        later = [p for p in post if p["t"] >= took_effect]
        result.update({
            "app_packets_click_to_effect": {"in": sum(1 for p in between if not p["out"]),
                                            "out": sum(1 for p in between if p["out"])},
            "app_packets_after_effect": len(later),
            "after_effect_new_connections": [p for p in later if is_new_connection(p)][:5],
            "after_effect_on_preswitch_flows": sum(1 for p in later if p["flow"] in preswitch),
            "after_effect_other": [p for p in later if p["flow"] not in preswitch][:5],
            "after_effect_by_process": dict(collections.Counter(
                p["proc"] for p in later).most_common(6)),
        })
    return result


s5 = s5_critical()


def packet_text(p):
    if not p:
        return "-"
    return (f"{utc(p['t'])} {p['proc']} {'out' if p['out'] else 'in'} {p['dst']} "
            f"[{p['flags']}] len {p['len']}")


s5_lines = ["S5 switch window (times UTC)"] + [f"  {m}" for m in s5["s5_marks"]]
if s5.get("reached_click"):
    s5_lines += [
        f"model bytes 10 s before the click: {s5['model_bytes_10s_before']}; at the click: "
        f"{s5['model_bytes_at_click']}; rises in those 10 s: "
        f"{len(s5['model_steps_last_10s_before_click'])}, the last at "
        f"{utc(s5['last_model_step_before_click'])}",
        f"app packets in the 3 s before the click: {s5['app_packets_3s_before_click']}",
        f"last app packet before the click: {packet_text(s5['last_app_packet_before_click'])}",
        f"clicked {utc(s5['clicked'])}; the mode took effect (settings written) "
        f"{utc(s5['took_effect'])}; settle {s5['settle_seconds']} s",
        f"model bytes: last rise after the click {utc(s5['last_model_rise_after_click'])}; "
        f"final {s5['model_bytes_final']}",
        f"app packets after the click: {s5['app_packets_after_click']}; last "
        f"{packet_text(s5['last_app_packet_after_click'])}",
        f"last incoming data after the click: {packet_text(s5['last_app_data_in_after_click'])}",
        f"first close (FIN/RST) sent by the app after the click: "
        f"{packet_text(s5['first_app_close_after_click'])} ({s5['app_closes_after_click']} in all)",
    ]
    if "app_packets_after_effect" in s5:
        s5_lines += [
            f"app packets between the click and the mode taking effect: "
            f"{s5['app_packets_click_to_effect']}",
            f"app packets after the mode took effect: {s5['app_packets_after_effect']} "
            f"(new outgoing connections {len(s5['after_effect_new_connections'])}, on flows "
            f"opened before the click {s5['after_effect_on_preswitch_flows']})",
        ]
else:
    s5_lines.append("the switch was not reached (see the marks above)")
(EVID / "s5-critical.txt").write_text("\n".join(s5_lines) + "\n", encoding="utf-8")

loss_lines = [f"tcpdump counter requests answered: {len([s for s in requested if 'received' in s])}"
              f" of {len(requested)}"]
for s in snapshots:
    loss_lines.append(f"  {utc(s['t'])} {s['label']}: captured {s.get('captured', '?')}, "
                      f"received {s.get('received', '?')}, dropped {s.get('dropped', '?')}")
for w in loss_windows:
    loss_lines.append(f"window {w['from']} -> {w['to']}: received {w['received']}, "
                      f"dropped {w['dropped']}")
loss_lines.append(f"S5 switch window (s5-before-switch -> s5-after-saved): "
                  f"{critical_loss if critical_loss else 'NOT MEASURED'}")
(EVID / "capture-loss.txt").write_text("\n".join(loss_lines) + "\n", encoding="utf-8")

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
    "offline_review": offline_review,
    "offline_resolver_teardowns": offline_teardowns,
    "switch": {"clicked": switch_clicked, "saved": saved,
               "app_packets_while_switching": len(transition_packets),
               "last_app_packet_while_switching": last_transition},
    "s5_critical": s5,
    "capture_loss": {"snapshots": snapshots, "windows": loss_windows,
                     "s5_switch_window": critical_loss},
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
        "Resolver: requests are new queries or registrations; teardowns end a connection or",
        "request opened earlier; unknown operations are listed for review.", "",
        "| phase | expectation | app packets (out, new connections) | resolver requests | teardowns | connections | unknown | top app destinations |",
        "|---|---|---|---|---|---|---|---|"]
for row in phases:
    out.append(f"| {row['phase'].replace('|', '/')} | {row['expectation']} | {row['app_packets']} "
               f"({row['app_packets_out']}, {row['app_new_connections']}) | "
               f"{row['app_dns_requests']} | {row['app_dns_teardowns']} | "
               f"{row['app_dns_connections']} | {row['app_dns_unknown']} | "
               f"{', '.join(f'{d} ({n})' for d, n in row['app_packet_destinations']) or '-'} |")
out += ["", f"Offline phases with app packets or resolver requests: {len(offline_violations)}"
        + "".join(f"\n- {p['phase']}: {p['app_packets']} packets, {p['app_dns_requests']} requests"
                  for p in offline_violations),
        f"Offline phases with resolver events to review (unknown or connection opened): "
        f"{len(offline_review)}" + "".join(f"\n- {p['phase']}: {p['app_dns_other_events']}"
                                            for p in offline_review),
        "Offline resolver teardowns (not requests): "
        + ("none" if not offline_teardowns else "".join(
            f"\n- {t['phase']}: {t['events']}" for t in offline_teardowns)),
        f"Switch clicked at {switch_clicked}, saved at {saved}; app packets while "
        f"switching: {len(transition_packets)}, last at {last_transition}", "",
        "## S5: the switch while the transfer runs", ""]
out += [f"    {line}" for line in s5_lines]
out += ["", "## Capture loss (tcpdump's own counters)", ""]
out += [f"    {line}" for line in loss_lines]
out += ["", "## App processes (the executables started and their descendants)", ""]
out += [f"- {pid}: {comm}" for pid, comm in helpers.items()]
out += ["", "## Accessibility (UI) steps", ""]
out += [f"- {k}: {' / '.join(v)}" for k, v in ui.items()]
out += ["", "## Packaged CLI steps", ""]
out += [f"- {k}: {' / '.join(v)}" for k, v in cli.items()]
(EVID / "summary.md").write_text("\n".join(out) + "\n", encoding="utf-8")
print("\n".join(out))

if ANNOTATE:
    def notice(title, text):
        print(f"::notice title={title}::{text.replace('%', ' pct').replace(chr(10), ' ')}")

    if s5.get("reached_click"):
        notice("S5 before the click",
               f"menu {utc(s5['menu_requested'])}, click {utc(s5['clicked'])}; model bytes "
               f"{s5['model_bytes_10s_before']} -> {s5['model_bytes_at_click']} in the last 10 s "
               f"({len(s5['model_steps_last_10s_before_click'])} rises, last "
               f"{utc(s5['last_model_step_before_click'])}); app pkts last 3 s "
               f"{s5['app_packets_3s_before_click']}; {s5['rising_mark']}")
        notice("S5 transfer stop and mode",
               f"mode took effect {utc(s5['took_effect'])} (settle {s5['settle_seconds']} s); "
               f"last model rise {utc(s5['last_model_rise_after_click'])}, final bytes "
               f"{s5['model_bytes_final']}; last app pkt "
               f"{packet_text(s5['last_app_packet_after_click'])}; first app FIN/RST "
               f"{packet_text(s5['first_app_close_after_click'])}")
        notice("S5 app traffic after the click",
               f"click->effect {s5.get('app_packets_click_to_effect')}; after effect "
               f"{s5.get('app_packets_after_effect')} pkts (new conns "
               f"{len(s5.get('after_effect_new_connections', []))}, pre-switch flows "
               f"{s5.get('after_effect_on_preswitch_flows')}, by {s5.get('after_effect_by_process')})")
    else:
        notice("S5", "the switch was not reached: " + "; ".join(s5["s5_marks"][-4:]))
    notice("Capture loss",
           f"switch window {critical_loss if critical_loss else 'NOT MEASURED'}; answered "
           f"{len([s for s in requested if 'received' in s])}/{len(requested)}; windows "
           + "; ".join(f"{w['from']}->{w['to']} drop {w['dropped']}/{w['received']}"
                       for w in loss_windows))
    controls = [c for c in calibration if c["attempt"].startswith(("control-", "pace-"))]
    notice("Controls in S5",
           "; ".join(f"{c['attempt']}: {'yes' if c['attributable'] else 'NO'} "
                     f"({c['packets_attributed_to_expected_process']} pkts{c['via'] and ', ' + c['via']}) "
                     f"{' / '.join(c['control_output'][:1])}" for c in controls) or "none")
    notice("Offline phases",
           f"violations {len(offline_violations)}: "
           + ("; ".join(f"{p['phase'][:40]} {p['app_packets']} pkts/{p['app_dns_requests']} req"
                        for p in offline_violations) or "none")
           + f"; review {len(offline_review)}; resolver teardowns "
           + ("; ".join(f"{t['phase'][:30]}: {len(t['events'])}" for t in offline_teardowns)
              or "none"))
    s6 = [p for p in phases if p["phase"].startswith("S6-")]
    notice("S6 network loss and return",
           f"{len(s6)} phases; app packets {sum(p['app_packets'] for p in s6)}, resolver requests "
           f"{sum(p['app_dns_requests'] for p in s6)}, teardowns "
           f"{sum(p['app_dns_teardowns'] for p in s6)}, unknown {sum(p['app_dns_unknown'] for p in s6)}; "
           f"start: {mark_label('S6-start')[:90]}")
