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
import hashlib
import ipaddress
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
CONTROL_NAMES = ("bfrcal-ctl", "bfrcal-child", "bfrcal-mark", "bfrcal-other", "bfrcal-quiet",
                 "bfrcal-hard", "dns-sd", "curl")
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
# S5's precise boundary: the mode takes effect when the app writes its
# settings (the mark's label carries that write time); the harness only
# notices later (run 13: 264 ms). The S5-offline-saved phase starts at the write.
harness_saved_mark = None
for index, (t, name) in enumerate(marks):
    written = re.search(r"written at ([0-9.]+)", name) if name.startswith("S5-offline-saved") else None
    if written:
        harness_saved_mark = t
        marks[index] = (float(written.group(1)), name)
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

# --- the syscall observer (DTrace, tools/observer-calibration/observe.d) -------
# Every process's Internet-family connect/connectx/sendto/sendmsg with pid,
# parent, destination (full port only with ph/pl) and the matched return,
# plus process exec records. It sees attempts that fail before a packet.
CALLS = ("CONNECT", "SENDTO", "SENDMSG", "CONNECTX")
d_events, d_pending, d_unmatched, d_lines = [], {}, [], 0
for raw in lines(RAW / "dtrace.out"):
    parts = raw.split()
    if not parts:
        continue
    kind, fields = parts[0], dict(p.split("=", 1) for p in parts[1:] if "=" in p)
    d_lines += 1
    try:
        t, pid = int(fields.get("t", "0")) / 1e9, int(fields.get("pid", "-1"))
    except ValueError:
        continue
    if kind == "EXEC":
        d_events.append({"kind": kind, "t": t, "pid": pid, "ppid": int(fields.get("ppid", "-1")),
                         "name": fields.get("name", "")})
    elif kind in CALLS:
        event = {"kind": kind, "t": t, "pid": pid, "ppid": int(fields.get("ppid", "-1")),
                 "tid": fields.get("tid"), "name": fields.get("name", ""),
                 "fam": int(fields["fam"]) if "fam" in fields else None,
                 "addr": fields.get("addr"), "port": None, "coherent": None,
                 "ret": None, "errno": None, "paired": False, "line": raw.strip()}
        if "port" in fields:
            if "ph" in fields and "pl" in fields:
                event["port"] = int(fields["ph"]) * 256 + int(fields["pl"])
                event["coherent"] = event["port"] == int(fields["port"])
            else:
                event["port"] = int(fields["port"]) & 0xff    # low byte only (calibration run 1)
        if event["addr"] and ":" in event["addr"]:
            try:
                event["addr"] = str(ipaddress.IPv6Address(event["addr"]))
            except ValueError:
                pass
        d_pending[event["tid"]] = event
        d_events.append(event)
    elif kind == "RET":
        event = d_pending.get(fields.get("tid"))
        if event is not None and event["pid"] == pid and fields.get("call") == event["kind"].lower():
            d_pending.pop(fields.get("tid"))
            event.update(ret=int(fields.get("ret", "0")), errno=int(fields.get("errno", "0")),
                         paired=True)
        else:
            d_unmatched.append(raw.strip())
d_ready = any(l.startswith("READY") for l in lines(RAW / "dtrace.out"))
d_err = [l.rstrip("\n") for l in lines(RAW / "dtrace.err")]
d_exec_names = {}
for e in d_events:
    if e["kind"] == "EXEC":
        d_exec_names.setdefault(e["pid"], []).append(e["name"])
# The app's lineage from the kernel's exec records: its executables and every descendant.
grew = True
while grew:
    before = len(app_pids)
    app_pids |= {e["pid"] for e in d_events if e["kind"] == "EXEC"
                 and (e["name"].startswith("BabelFishR") or e["ppid"] in app_pids)}
    grew = len(app_pids) != before
helpers = {p: comms.get(p) or "/".join(d_exec_names.get(p, ["?"])) for p in sorted(app_pids)}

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


def is_new_connection(p):
    """An outgoing SYN (not a SYN-ACK): the app opening a connection."""
    return p["out"] and "S" in p["flags"] and "." not in p["flags"]


# Every app packet gets a class. After S5's settings write a packet is a
# teardown only on a flow that existed before the write, as a FIN/RST or a
# zero-length ACK once that flow is closing; anything else is a new
# connection, payload or unknown - and counts against Offline Field Use.
settings_write = mark_time("S5-offline-saved")
preswitch_flows = {p["flow"] for p in all_app_packets
                   if settings_write is not None and p["t"] < settings_write}
closing_flows = set()
for p in all_app_packets:
    if is_new_connection(p):
        p["class"] = "new-connection"
    elif p["len"] > 0 or not p["flags"]:
        p["class"] = "payload"
    elif p["flow"] in preswitch_flows and ("F" in p["flags"] or "R" in p["flags"]
                                           or p["flow"] in closing_flows):
        p["class"] = "teardown"
    else:
        p["class"] = "unknown"
    if "F" in p["flags"] or "R" in p["flags"]:
        closing_flows.add(p["flow"])

# The app's attempts from the syscall observer: Internet-family destinations
# (loopback excluded), with the matched return and whether a packet left.


def is_loopback(addr):
    return bool(addr) and (addr.startswith("127.") or addr == "::1")


def attempt_outcome(e):
    if not e["paired"]:
        return "no matched return"
    if e["errno"] == 36:
        return "in progress"
    if e["errno"] == 0 and e["ret"] is not None and e["ret"] >= 0:
        return "ok"
    if e["errno"] and e["ret"] is not None and e["ret"] < 0:
        return f"failed errno {e['errno']}"
    return f"contradictory (ret {e['ret']}, errno {e['errno']})"


app_attempts = collections.defaultdict(list)    # phase -> [attempt]
for e in d_events:
    if e["kind"] not in CALLS or e["pid"] not in app_pids or is_loopback(e["addr"]):
        continue
    if e["kind"] != "CONNECTX" and e["fam"] not in (2, 30):
        continue
    sent = [p for p in all_app_packets if abs(p["t"] - e["t"]) <= 2 and p["out"]
            and e["addr"] and p["dst"].rsplit(":", 1)[0] == e["addr"]]
    outcome = attempt_outcome(e)
    app_attempts[phase_at(e["t"])].append({
        "t": round(e["t"], 6), "pid": e["pid"], "ppid": e["ppid"], "name": e["name"],
        "op": e["kind"].lower(), "dest": f"{e['addr']}:{e['port']}" if e["addr"] else "(not decoded)",
        "port_coherent": e["coherent"], "outcome": outcome, "packets_out_within_2s": len(sent),
        "before_a_packet": outcome.startswith("failed") and not sent})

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
    "silent-child": ("a child of bfrcal-ctl that makes no network call", "bfrcal-quiet", "none"),
    "tcp6-direct-by-hardened-child": ("TCP to [2001:db8::1]:40006 by an ad hoc hardened-runtime "
                                      "child (fails before a packet)", "bfrcal-hard", "packet"),
    "tcp6-direct-by-python-child": ("TCP to [2001:db8::1]:40008 by a Python child (re-executes "
                                    "as Python; fails before a packet)", "python", "packet"),
}
OUTAGE = {
    "before": "DNS and TCP to example.com by bfrcal-ctl, the network up (succeeds); TCP to "
              "192.0.2.1 by bfrcal-child and to 192.0.2.1:40005 by the unrelated bfrcal-other",
    "during": "DNS and TCP to example.com by bfrcal-ctl, and TCP straight to 192.0.2.1 "
              "by bfrcal-child and bfrcal-other, the interface down (fail before a packet)",
    "after": "DNS and TCP to example.com by bfrcal-ctl, the network back (succeeds); TCP to "
             "192.0.2.1 by bfrcal-child and bfrcal-other",
}


def exec_names(pid):
    return [n.lower() for n in d_exec_names.get(pid, [])]


def syscall_view(key, process):
    """What the syscall observer saw in a probe window: every control-family
    call there, and whether the expected process made one (by its exec chain)."""
    window = next(((s, e) for s, e, k in probe_windows if k == key), None)
    if window is None:
        return [], False, False
    calls = [e for e in d_events if e["kind"] in CALLS and window[0] <= e["t"] < window[1] + 0.5
             and (e["name"].lower().startswith(CONTROL_NAMES) or e["name"].lower().startswith("python")
                  or any(n.startswith("python") for n in exec_names(e["pid"])))]
    mine = [e for e in calls if e["name"].lower().startswith(process)
            or any(n.startswith(process) for n in exec_names(e["pid"]))]
    started = any(e["kind"] == "EXEC" and window[0] <= e["t"] < window[1] + 0.5
                  and e["name"].lower().startswith(process) for e in d_events)
    text = [f"{e['name']}:{e['pid']}<-{e['ppid']} {e['kind'].lower()} "
            f"{e['addr']}:{e['port']} {attempt_outcome(e)}" for e in calls][:6]
    return text, bool(mine), started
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
    # Around the outage the network attempts are the direct ones, by the
    # control's child and by the unrelated origin; the control's own DNS and
    # TCP fail in the resolver before any connect.
    calls_seen, syscall_ok, started = syscall_view(key, "bfrcal-child" if outage else process)
    by_resolver = any(c.startswith(process) for c in clients)
    silent = match is not None and kind == "none"
    unrelated = None
    if outage:
        window = next(((s, e) for s, e, k in probe_windows if k == key), None)
        ctl_pids = {e["pid"] for e in d_events if e["kind"] == "EXEC" and e["name"] == "bfrcal-ctl"}
        others = [e for e in d_events if e["kind"] in CALLS and window
                  and window[0] <= e["t"] < window[1] + 0.5 and e["name"].startswith("bfrcal-other")]
        unrelated = (bool(others) and all(e["ppid"] not in ctl_pids for e in others)) if d_events else None
    calibration.append({
        "attempt": what, "expected": expected, "expected_process": process,
        "control_output": result[:3],
        "packets_attributed_to_expected_process": len(own),
        "packet_examples": attributed_packets,
        "resolver_packets_attributed_to": resolver,
        "resolver_log_clients": clients,
        "syscall_calls": calls_seen,
        "unrelated_origin_separate": unrelated,
        "attributable": (started and not syscall_ok and not own) if silent
        else bool(own) or by_resolver or syscall_ok,
        "via": ("syscall observer: started, no network call" if silent else
                " + ".join(v for v, ok in (("packet metadata", own), ("resolver log", by_resolver),
                                            ("syscall observer", syscall_ok)) if ok)),
    })


# --- per phase -----------------------------------------------------------------
phases = []
seen = set()
for _, name in marks:
    if name.startswith(PHASELESS) or name in seen:
        continue
    seen.add(name)
    packets = app_packets.get(name, [])
    dns = dns_app.get(name, [])
    attempts = app_attempts.get(name, [])
    by_kind = collections.defaultdict(list)
    for d in dns:
        by_kind[d["kind"]].append(d)
    classes = collections.Counter(p.get("class", "unknown") for p in packets)
    phases.append({
        "phase": name, "expectation": expectation(name),
        "app_packets": len(packets),
        "app_packets_out": sum(1 for p in packets if p["out"]),
        "app_packets_teardown": classes["teardown"],
        "app_packet_classes": dict(classes),
        "app_syscall_attempts": len(attempts),
        "app_syscall_failed_before_a_packet": sum(1 for a in attempts if a["before_a_packet"]),
        "app_syscall_examples": attempts[:4],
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
# A violation: any app packet other than the teardown of a flow opened before
# the S5 settings write, any resolver request, any syscall attempt to an
# Internet destination (including one that failed before a packet).
offline_violations = [p for p in offline if p["app_packets"] - p["app_packets_teardown"]
                      or p["app_dns_requests"] or p["app_syscall_attempts"]]
offline_packet_teardowns = [{"phase": p["phase"], "packets": p["app_packets_teardown"]}
                            for p in offline if p["app_packets_teardown"]]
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

# --- the evidence itself: SIP as found, the syscall observer, archived vs analysed --
sip = next((l.strip() for l in lines(EVID / "environment.txt")
            if "System Integrity Protection status" in l), "SIP state not recorded")


def file_facts(path):
    if not path.exists():
        return None
    data = path.read_bytes()
    return {"bytes": len(data), "lines": data.count(b"\n"),
            "sha256": hashlib.sha256(data).hexdigest()}


raw_trace, archived_trace = file_facts(RAW / "dtrace.out"), file_facts(EVID / "dtrace.out")
drain = [l.strip() for l in lines(EVID / "observer-drain.txt") if l.strip()]
stopping = mark_time("observers-stopping")
trace_times = [int(m.group(1)) / 1e9 for m in (re.search(r"\bt=(\d+)", l) for l in lines(RAW / "dtrace.out")) if m]
coverage = {"first_record": utc(min(trace_times)) if trace_times else None,
            "last_record": utc(max(trace_times)) if trace_times else None,
            "observers_started": utc(mark_time("observers-started")),
            "observers_stopping": utc(stopping)}
coverage["covers_run"] = bool(trace_times) and mark_time("observers-started") is not None and \
    min(trace_times) <= mark_time("observers-started") and \
    max(trace_times) >= (stopping or max(t for t, _ in marks))
d_drops = [l for l in d_err if "drop" in l.lower()]
d_probe_errors = [l for l in d_err if "error on enabled probe" in l]
problems = []
if raw_trace is None:
    problems.append("the raw dtrace.out is MISSING: no syscall observation")
elif not d_ready:
    problems.append("DTrace never reported READY")
if stopping is None:
    problems.append("interim analysis: the observers are still running; the archived copy is "
                    "made when they stop")
else:
    if archived_trace is None:
        problems.append("the archived dtrace.out is MISSING")
    elif raw_trace is not None and archived_trace != raw_trace:
        problems.append(f"archived dtrace.out ({archived_trace['lines']} lines) differs from the "
                        f"one analysed ({raw_trace['lines']} lines)")
    if not drain:
        problems.append("no observer-drain record")
    problems += [l for l in drain if "PARTIAL" in l]
if d_drops or d_probe_errors:
    problems.append(f"DTrace reported {len(d_drops)} drop lines and {len(d_probe_errors)} probe errors")
if d_unmatched:
    problems.append(f"{len(d_unmatched)} syscall returns matched no call")
if raw_trace is not None and not coverage["covers_run"]:
    problems.append("the syscall trace does not cover the whole run")
integrity = {"raw": raw_trace, "archived": archived_trace,
             "archived_equals_analysed": raw_trace is not None and raw_trace == archived_trace,
             "drain": drain or None, "coverage": coverage, "problems": problems}
selftest = [l.strip() for l in lines(EVID / "cli-selftest-fresh.txt")
            if re.search(r"SELFTEST|task \d|exit status", l, re.I)][-6:]
controls_live = {c["attempt"]: c["attributable"] for c in calibration
                 if c["attempt"].startswith(("outage-", "control-"))}
offline_attempts = [dict(a, phase=p["phase"]) for p in offline for a in p["app_syscall_examples"]]
syscall_lines = [f"SIP as found: {sip}",
                 f"syscall observer: ready={d_ready}, records={d_lines}, calls by the app "
                 f"(Internet destinations) {sum(len(v) for v in app_attempts.values())}",
                 f"evidence problems: {problems or 'none'}",
                 f"archived dtrace.out equals the analysed one: {integrity['archived_equals_analysed']}",
                 f"coverage: {coverage}",
                 f"S5 boundary: settings written {utc(settings_write)}, harness mark "
                 f"{utc(harness_saved_mark)}", "app attempts by phase:"]
syscall_lines += [f"  {p['phase'][:60]} [{p['expectation']}]: {p['app_syscall_attempts']} "
                  f"({p['app_syscall_failed_before_a_packet']} failed before a packet)"
                  for p in phases if p["app_syscall_attempts"]] or ["  none"]
syscall_lines += ["offline attempts (examples):"] + [f"  {a}" for a in offline_attempts[:10]]
(EVID / "syscall-attempts.txt").write_text("\n".join(syscall_lines) + "\n", encoding="utf-8")

summary = {
    "sip": sip,
    "evidence_integrity": integrity,
    "syscall_observer": {"ready": d_ready, "records": d_lines, "unmatched_returns": len(d_unmatched),
                         "drops": d_drops[:5], "probe_errors": len(d_probe_errors),
                         "app_attempts_by_phase": {p["phase"]: p["app_syscall_attempts"]
                                                   for p in phases if p["app_syscall_attempts"]}},
    "s5_boundary": {"settings_write": settings_write, "harness_mark": harness_saved_mark},
    "offline_packet_teardowns": offline_packet_teardowns,
    "controls_live": controls_live,
    "selftest": selftest,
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
out += ["", "## Syscall observer and evidence", ""] + [f"    {l}" for l in syscall_lines]
out += ["", f"Controls live (before/during/after): {controls_live}",
        f"Offline packet teardowns (flows opened before the S5 write; not requests): "
        f"{offline_packet_teardowns or 'none'}",
        f"Packaged self-test: {' / '.join(selftest) or 'not run'}"]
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
out += ["", f"Offline phases with app packets (other than teardown), resolver requests or syscall "
        f"attempts: {len(offline_violations)}"
        + "".join(f"\n- {p['phase']}: {p['app_packets']} packets ({p['app_packet_classes']}), "
                  f"{p['app_dns_requests']} requests, {p['app_syscall_attempts']} syscall attempts"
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
    controls = [c for c in calibration if c["attempt"].startswith(("control-", "pace-", "outage-"))
                or c["attempt"] in ("tcp6-direct-by-child", "mdns-query", "silent-child",
                                    "tcp6-direct-by-hardened-child", "tcp6-direct-by-python-child")]
    notice("Controls",
           "; ".join(f"{c['attempt']}: {'yes' if c['attributable'] else 'NO'} ({c['via'] or '-'})"
                     for c in controls) or "none")
    notice("Offline phases",
           f"violations {len(offline_violations)}: "
           + ("; ".join(f"{p['phase'][:40]} {p['app_packets']} pkts {p['app_packet_classes']}/"
                        f"{p['app_dns_requests']} req/{p['app_syscall_attempts']} syscalls"
                        for p in offline_violations) or "none")
           + f"; review {len(offline_review)}; packet teardowns {offline_packet_teardowns or 'none'}"
           + "; resolver teardowns "
           + ("; ".join(f"{t['phase'][:30]}: {len(t['events'])}" for t in offline_teardowns)
              or "none"))
    notice("Observer and evidence",
           f"{sip}; dtrace ready={d_ready} records={d_lines} unmatched returns {len(d_unmatched)}; "
           f"archived=analysed {integrity['archived_equals_analysed']}; coverage "
           f"{coverage['first_record']}..{coverage['last_record']} covers run "
           f"{coverage['covers_run']}; problems {problems or 'none'}")
    notice("App syscall attempts",
           f"by phase {summary['syscall_observer']['app_attempts_by_phase'] or 'none'}; offline "
           f"examples {[(a['phase'][:24], a['op'], a['dest'], a['outcome']) for a in offline_attempts[:4]]}; "
           f"S5 write {utc(settings_write)} vs harness mark {utc(harness_saved_mark)}")
    notice("Packaged self-test", " / ".join(selftest) or "not run")
    s6 = [p for p in phases if p["phase"].startswith("S6-")]
    notice("S6 network loss and return",
           f"{len(s6)} phases; app packets {sum(p['app_packets'] for p in s6)}, resolver requests "
           f"{sum(p['app_dns_requests'] for p in s6)}, teardowns "
           f"{sum(p['app_dns_teardowns'] for p in s6)}, unknown {sum(p['app_dns_unknown'] for p in s6)}; "
           f"start: {mark_label('S6-start')[:90]}")
