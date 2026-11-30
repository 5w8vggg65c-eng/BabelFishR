"""Judge the observer calibration: for each control, what each observer saw.

usage: python3 analyze.py EVIDENCE_DIR RAW_DIR [--annotate]

For every control window (timeline.tsv "ctl-NAME-start" .. "ctl-NAME-end"):

- origin, by lineage from the kernel's EXEC records: the control (bfrcal-ctl)
  by its own exec in the window, a child as the process whose parent is that
  control (followed by pid through a re-exec - the Python child re-executes
  as "Python"), an unrelated origin as one whose parent is NOT the control;
- the origin's calls (by pid, not by name) and their destinations: a match
  needs the full 16-bit port, which only a trace with ph=/pl= fields has. A
  trace without them (calibration run 1, 420fdd3) recorded only the port's
  low byte: its records are low-byte candidates and the control is PARTIAL,
  never a full match, even when exactly one low byte agrees. Two or more
  matching calls are AMBIGUOUS; a call to another destination and the
  intended destination reached from another pid are listed, not dropped;
- the process table (0.2 s), the packet capture (from the origin, and to the
  destination) with the capture's loss for the window, the fallback
  (fs_usage -f network, joined to the matched call by thread id when it can
  be), and the control's printout (a cross-check only);
- the evidence itself: whether the archived dtrace.out is the one analysed
  (lines and sha256 against RAW), the observer-drain record, any earlier
  analysis's record count, and the runner's SIP state.

Writes calibration.json, calibration.md and the scoped extracts; --annotate
prints the headline per control as GitHub notices.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import pathlib
import re
import sys
import datetime as dt

EVID = pathlib.Path(sys.argv[1])
RAW = pathlib.Path(sys.argv[2])
ANNOTATE = "--annotate" in sys.argv[3:]

ERRNO = {0: "OK", 36: "EINPROGRESS", 49: "EADDRNOTAVAIL", 50: "ENETDOWN",
         51: "ENETUNREACH", 60: "ETIMEDOUT", 61: "ECONNREFUSED", 64: "EHOSTDOWN",
         65: "EHOSTUNREACH"}
CONTROL_NAMES = ("bfrcal-ctl", "bfrcal-child", "bfrcal-other", "bfrcal-quiet",
                 "bfrcal-hard", "bfrcal-mark", "python")
CALLS = ("CONNECT", "SENDTO", "SENDMSG", "CONNECTX")

#: control -> (origin name prefix, relation to bfrcal-ctl, operation, address, port, outcome)
EXPECT = {
    "positive-child": ("bfrcal-child", "child", "connect", None, 80, "connects"),
    "silent-child": ("bfrcal-quiet", "child", None, None, None, "no call"),
    "ipv6-child": ("bfrcal-child", "child", "connect", "2001:db8::1", 40002, "fails"),
    "mcast": ("bfrcal-ctl", "self", "sendto", "224.0.0.251", 5353, "fails or sends"),
    "ipv6-hardened": ("bfrcal-hard", "child", "connect", "2001:db8::1", 40006, "fails"),
    "ipv6-python": ("python", "child", "connect", "2001:db8::1", 40008, "fails"),
    "outage-ipv4/child": ("bfrcal-child", "child", "connect", "192.0.2.1", 40003, "fails"),
    "outage-ipv4/unrelated": ("bfrcal-other", "not-child", "connect", "192.0.2.1", 40005, "fails"),
    "positive-after": ("bfrcal-child", "child", "connect", None, 80, "connects"),
}
OUTPUT = {"outage-ipv4/child": "control-outage-ipv4-child.txt",
          "outage-ipv4/unrelated": "control-outage-unrelated.txt"}


def lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            yield from handle
    except FileNotFoundError:
        return


def utc(t):
    if t is None:
        return "-"
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%H:%M:%S.%f") + "Z"


def is_control(name):
    return name.lower().startswith(CONTROL_NAMES)


def file_facts(path):
    if not path.exists():
        return None
    data = path.read_bytes()
    return {"lines": sum(1 for l in data.splitlines() if l.strip()),
            "sha256": hashlib.sha256(data).hexdigest()}


# --- the run's own record ------------------------------------------------------
marks = []
for line in lines(EVID / "timeline.tsv"):
    when, _, label = line.rstrip("\n").partition("\t")
    try:
        marks.append((float(when), label))
    except ValueError:
        continue
marks.sort()
windows = {}
for t, label in marks:
    found = re.match(r"ctl-(\S+)-start$", label)
    if found:
        end = next((t2 for t2, l2 in marks if t2 >= t and l2 == f"ctl-{found.group(1)}-end"),
                   None)
        windows[found.group(1)] = (t, end if end is not None else t + 30)
sip = next((l.strip() for l in lines(EVID / "environment.txt")
            if "System Integrity Protection status" in l), "SIP state not recorded")

# --- the evidence itself: archived vs analysed --------------------------------------
prior = None
try:
    prior = json.loads((EVID / "calibration.json").read_text())["observer"]["records"]
except (FileNotFoundError, KeyError, ValueError, TypeError):
    pass
analysed, archived = file_facts(RAW / "dtrace.out"), file_facts(EVID / "dtrace.out")
drain = [l.strip() for l in lines(EVID / "observer-drain.txt") if l.strip()]
integrity = {"analysed": analysed, "archived": archived, "drain_record": drain or None,
             "earlier_analysis_records": prior}
problems = []
if analysed is None:
    problems.append("the raw dtrace.out (RAW_DIR) is MISSING: nothing was analysed from it")
if archived is None:
    problems.append("the archived dtrace.out (EVIDENCE_DIR) is MISSING: the analysed trace "
                    "cannot be checked against the evidence")
if analysed and archived and analysed != archived:
    problems.append(f"archived dtrace.out ({archived['lines']} lines) differs from the one "
                    f"analysed ({analysed['lines']} lines)")
if prior is not None and analysed and prior != analysed["lines"]:
    problems.append(f"an earlier analysis counted {prior} observer records; this dtrace.out has "
                    f"{analysed['lines']}: the archived trace is PARTIAL")
if not drain:
    problems.append("no observer-drain record: whether the observers had flushed before the "
                    "copy is unknown")
problems += [l for l in drain if "PARTIAL" in l]
integrity["problems"] = problems

# --- the syscall observer -----------------------------------------------------------
events, pending, execs, unpaired_returns = [], {}, {}, []
observer_lines = 0
for raw in lines(RAW / "dtrace.out"):
    parts = raw.split()
    if not parts:
        continue
    kind = parts[0]
    fields = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
    observer_lines += 1
    try:
        t = int(fields.get("t", "0")) / 1e9
        pid = int(fields.get("pid", "-1"))
    except ValueError:
        continue
    if kind == "EXEC":
        event = {"kind": kind, "t": t, "pid": pid, "ppid": int(fields["ppid"]),
                 "name": fields.get("name", ""), "line": raw.strip()}
        execs.setdefault(pid, []).append(event)
        events.append(event)
    elif kind in CALLS + ("SOCKET", "OTHER"):
        event = {"kind": kind, "t": t, "pid": pid, "ppid": int(fields.get("ppid", "-1")),
                 "tid": fields.get("tid"), "name": fields.get("name", ""),
                 "fam": int(fields["fam"]) if "fam" in fields else (
                     int(fields["domain"]) if "domain" in fields else None),
                 "addr": fields.get("addr"), "errno": None, "ret": None, "line": raw.strip()}
        event["ret_paired"] = False
        if "port" in fields:
            # port= as printed, and (newer traces) the two raw bytes. A full
            # port is only accepted when both agree; see dest_state().
            event["port_field"] = int(fields["port"])
            if "ph" in fields and "pl" in fields:
                full = int(fields["ph"]) * 256 + int(fields["pl"])
                event.update(port=full, width="full",
                             consistent=(full == event["port_field"]))
            else:
                event.update(port=event["port_field"] & 0xff, width="low-byte", consistent=None)
        if event["addr"] and ":" in event["addr"]:
            try:
                event["addr"] = str(ipaddress.IPv6Address(event["addr"]))
            except ValueError:
                pass
        if kind == "SOCKET":
            event["ret"], event["errno"] = int(fields.get("ret", "0")), int(fields.get("errno", "0"))
        elif kind != "OTHER":
            pending[event["tid"]] = event
        events.append(event)
    elif kind == "RET":
        # A return belongs to the call only if pid, thread and call name all match.
        event = pending.get(fields.get("tid"))
        if (event is not None and event["pid"] == pid
                and fields.get("call") == event["kind"].lower()):
            pending.pop(fields.get("tid"))
            event["ret"], event["errno"] = int(fields.get("ret", "0")), int(fields.get("errno", "0"))
            event["ret_paired"] = True
            event["line"] += " | " + raw.strip()
        else:
            unpaired_returns.append(raw.strip())
observer_ready = any(l.startswith("READY") for l in lines(RAW / "dtrace.out"))
dtrace_err = [l.rstrip("\n") for l in lines(RAW / "dtrace.err")]
drops = [l for l in dtrace_err if "drop" in l.lower()]
probe_errors = [l for l in dtrace_err if "error on enabled probe" in l]
widths = sorted({e["width"] for e in events if "width" in e})
inconsistent = [e["line"] for e in events if e.get("consistent") is False]

# --- the process table (independent pid -> parent) ------------------------------------
table = {}
for raw in lines(RAW / "procs.log"):
    parts = raw.split(None, 3)
    if len(parts) == 4 and parts[1].isdigit() and parts[2].isdigit():
        table.setdefault(int(parts[1]), set()).add((int(parts[2]), parts[3].strip().split("/")[-1]))

# --- the packet capture ---------------------------------------------------------------
PROC = re.compile(r"(?<![a-z])proc ([^:,()]+):(\d+)")
EPROC = re.compile(r"\beproc ([^:,()]+):(\d+)")
FLOW = re.compile(r"\bIP6? (\S+)\.(\d+) > (\S+?)\.(\d+):")
packets = []
for raw in lines(RAW / "packets.txt"):
    try:
        t = float(raw.split(" ", 1)[0])
    except ValueError:
        continue
    proc, eproc, flow = PROC.search(raw), EPROC.search(raw), FLOW.search(raw)
    names = [m.group(1) for m in (proc, eproc) if m]
    if not (any(is_control(n) for n in names) or any(
            a in raw for a in ("2001:db8::1", "224.0.0.251", "192.0.2.1."))):
        continue
    packets.append({"t": t, "pids": [int(m.group(2)) for m in (proc, eproc) if m],
                    "line": raw.rstrip("\n"),
                    "dst": (flow.group(3), int(flow.group(4))) if flow else None})
(EVID / "packets-of-interest.txt").write_text("".join(p["line"] + "\n" for p in packets),
                                              encoding="utf-8")

# --- capture loss per window ------------------------------------------------------------
COUNTERS = (("captured", r"(\d+) packets? captured"), ("received", r"(\d+) packets? received by filter"),
            ("dropped", r"(\d+) packets? dropped by kernel"))
snapshots, report = [], None
for raw in lines(RAW / "tcpdump.err"):
    request = re.match(r"STATS-REQUEST (\S+) (.*)", raw.strip())
    if request:
        snapshots.append({"label": request.group(2), "t": float(request.group(1))})
        continue
    found = {k: int(m.group(1)) for k, pat in COUNTERS if (m := re.search(pat, raw))}
    if not found:
        continue
    if "captured" in found or report is None or any(k in report for k in found):
        report = snapshots[-1] if snapshots and "captured" not in snapshots[-1] \
            and snapshots[-1]["t"] is not None else None
        if report is None:
            report = {"label": "tcpdump exit", "t": None}
            snapshots.append(report)
    report.update(found)
by_label = {s["label"]: s for s in snapshots}


def window_loss(name):
    a, b = by_label.get(f"{name}-before"), by_label.get(f"{name}-after")
    if not (a and b and "dropped" in a and "dropped" in b):
        return None
    return {"received": b["received"] - a["received"], "dropped": b["dropped"] - a["dropped"]}


# --- the fallback: fs_usage -f network ----------------------------------------------------
FS = re.compile(r"^(\d\d:\d\d:\d\d\.\d+)\s+(\S+)\s+(.*?)\s+(\S+)\.(\d+)\s*$")
offset = next((re.search(r"timezone: ([+-])(\d\d)(\d\d)", l) for l in lines(EVID / "environment.txt")
               if l.startswith("timezone: ")), None)
zone = (dt.timezone(dt.timedelta(hours=int(offset.group(2)), minutes=int(offset.group(3)))
                    * (1 if offset.group(1) == "+" else -1)) if offset else dt.timezone.utc)
day = dt.datetime.fromtimestamp(marks[0][0], zone).date() if marks else None
fs_source = RAW / "fs_usage.out"
fs_rows = []
for raw in lines(fs_source):
    found = FS.match(raw.rstrip("\n"))
    if not found or not is_control(found.group(4)):
        continue
    errno = re.search(r"\[\s*(\d+)\]", found.group(3))
    tod = dt.datetime.strptime(found.group(1), "%H:%M:%S.%f").time()
    fs_rows.append({"t": dt.datetime.combine(day, tod, zone).timestamp() if day else None,
                    "call": found.group(2), "name": found.group(4), "thread": found.group(5),
                    "errno": int(errno.group(1)) if errno else 0, "line": raw.rstrip("\n")})
(EVID / "fs_usage-of-interest.txt").write_text("".join(r["line"] + "\n" for r in fs_rows),
                                              encoding="utf-8")


# --- per control ---------------------------------------------------------------------------
def in_window(t, w):
    return t is not None and w[0] <= t <= w[1] + 0.5


def call_text(e):
    if e is None:
        return None
    dest = f"{e['addr']}:{e['port']}" if e.get("addr") else None
    return {"t": utc(e["t"]), "pid": e["pid"], "ppid": e["ppid"], "tid": e["tid"],
            "name": e["name"], "op": e["kind"].lower(), "dest": dest, "family": e["fam"],
            "port_width": e.get("width"), "port_field": e.get("port_field"),
            "port_coherent": e.get("consistent"), "return_matched": e.get("ret_paired", False),
            "ret": e["ret"], "errno": e["errno"],
            "errno_name": ERRNO.get(e["errno"], str(e["errno"])) if e["errno"] is not None else None}


def expected_family(addr):
    """AF_INET6 (30) for an IPv6 destination, AF_INET (2) otherwise (the
    positives connect to example.com by name, which bfrcal resolves as IPv4)."""
    return 30 if addr and ":" in addr else 2


def dest_state(e, addr, port):
    """How a call's recorded destination relates to the intended one:
    'full' (the address and a coherent full port), 'low-byte' (only an old
    trace's low byte, which cannot prove a port), 'incoherent' (port= and the
    raw bytes disagree while either names the port), or None (elsewhere)."""
    if port is None or e.get("port") is None or (addr is not None and e.get("addr") != addr):
        return None
    if e.get("width") == "full":
        if e.get("consistent") is False:
            return "incoherent" if port in (e["port"], e.get("port_field")) else None
        return "full" if e["port"] == port else None
    return "low-byte" if e["port"] == (port & 0xff) else None


def outcome_of(e):
    """What the matched return says: 'failed', 'ok', 'in progress', 'unknown'
    (no matched return) or 'contradictory' (errno and return value disagree)."""
    if not e.get("ret_paired"):
        return "unknown"
    if e["errno"] == 36:
        return "in progress"
    if e["errno"] == 0 and e["ret"] is not None and e["ret"] >= 0:
        return "ok"
    if e["errno"] and e["ret"] is not None and e["ret"] < 0:
        return "failed"
    return "contradictory"


def defects(e, op, family, state):
    """Why a call that reached the destination cannot calibrate the control."""
    found = []
    if e["kind"].lower() != op:
        found.append(f"operation {e['kind'].lower()} (expected {op})")
    if e.get("fam") != family:
        found.append(f"address family {e.get('fam')} (expected {family})")
    if state == "incoherent":
        found.append(f"contradictory port fields (port={e.get('port_field')}, raw bytes give {e['port']})")
    if not e.get("ret_paired"):
        found.append("no return matched by pid, thread and operation")
    elif outcome_of(e) == "contradictory":
        found.append(f"contradictory return (ret={e['ret']}, errno={e['errno']})")
    return found


def judge(key):
    origin, relation, op, addr, port, outcome = EXPECT[key]
    wname = key.split("/")[0]
    w = windows.get(wname)
    result = {"control": key, "expected": {"origin": origin, "relation": relation, "op": op,
                                           "family": expected_family(addr) if op else None,
                                           "address": addr, "port": port, "outcome": outcome}}
    if w is None:
        result["verdict"] = "NOT RUN (no window)"
        return result
    result["window"] = [utc(w[0]), utc(w[1])]
    win_execs = [e for e in events if e["kind"] == "EXEC" and in_window(e["t"], w)]
    ctls = sorted({e["pid"] for e in win_execs if e["name"] == "bfrcal-ctl"})
    ctl = ctls[0] if ctls else None
    result["control_pid_from_kernel"] = ctl
    # Origin by lineage: every exec name a pid had (a re-exec keeps the pid).
    names_of = {pid: [e["name"] for e in execs.get(pid, [])] for pid in {e["pid"] for e in win_execs}}
    named = {pid for pid, names in names_of.items()
             if any(n.lower().startswith(origin) for n in names)}
    first_parent = {pid: execs[pid][0]["ppid"] for pid in names_of}
    if relation == "self":
        origins = [ctl] if ctl is not None else []
    elif relation == "child":
        origins = sorted(pid for pid in named if first_parent.get(pid) in ctls)
    else:
        origins = sorted(pid for pid in named if first_parent.get(pid) not in ctls)
    result["origin_candidates"] = origins
    origin_pid = origins[0] if len(origins) == 1 else None
    if len(origins) > 1:
        result["verdict"] = f"AMBIGUOUS: {len(origins)} processes fit the origin {origins}"
        return result
    result["origin_pid_from_kernel"] = origin_pid
    result["origin_exec_names"] = names_of.get(origin_pid, [])
    parent = first_parent.get(origin_pid) if origin_pid is not None else None
    result["origin_parent_from_kernel"] = parent
    if relation == "child" and parent in ctls:
        result["control_pid_from_kernel"] = parent
    result["lineage_ok"] = origin_pid is not None and (
        origin_pid == ctl if relation == "self" else
        parent in ctls if relation == "child" else parent not in ctls)
    seen = table.get(origin_pid, set()) if origin_pid else set()
    result["process_table"] = (sorted(f"ppid {pp} {comm}" for pp, comm in seen) if seen
                               else "not sampled (shorter-lived than the 0.2 s table)")
    result["process_table_agrees"] = None if not seen else any(pp == parent for pp, _ in seen)
    # The origin's calls: those that reached the intended destination are all
    # kept as evidence, with what (if anything) stops each from calibrating.
    family = expected_family(addr)
    own = [e for e in events if e["kind"] in CALLS and e["pid"] == origin_pid and in_window(e["t"], w)]
    state = {id(e): dest_state(e, addr, port) for e in own}
    reaching = [e for e in own if state[id(e)]]
    result["observed_calls_to_destination"] = [
        dict(call_text(e), match=state[id(e)], outcome=outcome_of(e),
             defects=defects(e, op, family, state[id(e)])) if op else call_text(e)
        for e in reaching]
    sound = [e for e in reaching if op and not defects(e, op, family, state[id(e)])]
    full = [e for e in sound if state[id(e)] == "full"]
    low = [e for e in sound if state[id(e)] == "low-byte"]
    elsewhere = [e for e in events if e["kind"] in CALLS and e["pid"] != origin_pid
                 and in_window(e["t"], w) and port is not None and dest_state(e, addr, port)]
    result["calls_to_other_destinations"] = [call_text(e) for e in own if not state[id(e)]][:6]
    result["intended_destination_from_other_pids"] = [call_text(e) for e in elsewhere][:6]
    chosen = full[0] if len(full) == 1 else (low[0] if not full and len(low) == 1 else None)
    result["intended_call"] = call_text(chosen)
    # Packets: from the origin, and to the intended destination (by port only when known in full).
    from_pid = [p for p in packets if origin_pid in p["pids"] and in_window(p["t"], w)]
    to_dest = [p for p in packets if in_window(p["t"], w) and p["dst"] and port is not None
               and p["dst"][1] == port and (addr is None or p["dst"][0] == addr)]
    to_addr = [p for p in from_pid if addr and p["dst"] and p["dst"][0] == addr]
    sent = [p for p in from_pid if p["dst"] and port is not None and p["dst"][1] == port
            and (addr is None or p["dst"][0] == addr)]
    result["packets_from_origin"] = len(from_pid)
    result["packets_to_destination"] = len(to_dest)
    result["packets_from_origin_to_address"] = len(to_addr)
    loss = window_loss(wname)
    result["capture_loss"] = loss
    loss_text = ("capture loss NOT MEASURED for the window" if loss is None else
                 f"capture dropped {loss['dropped']} of {loss['received'] + loss['dropped']}"
                 if loss["dropped"] else f"capture dropped 0 of {loss['received']}")
    # The fallback: joined to the chosen call by thread id, else by the origin's exec names.
    names = [n.lower() for n in result["origin_exec_names"]] or [origin]
    fs = [r for r in fs_rows if in_window(r["t"], w) and (
        (chosen is not None and r["thread"] == str(chosen["tid"]))
        or any(r["name"].lower().startswith(n[:15]) for n in names))]
    result["fallback_join"] = ("thread id" if chosen is not None and any(
        r["thread"] == str(chosen["tid"]) for r in fs) else "name only" if fs else "none")
    result["fallback_records"] = [f"{r['call']} errno={r['errno']} {r['name']}.{r['thread']}"
                                  for r in fs][:6]
    out_path = EVID / OUTPUT.get(key, f"control-{wname}.txt")
    text = out_path.read_text(errors="replace") if out_path.exists() else ""
    printed = [int(p) for p in re.findall(r"\[(\d+)\] (?:tcp|mdns|udp|dns)", text)]
    result["printout"] = [l for l in text.splitlines() if l and not l.startswith("exit")][:3]
    result["printout_pid_agrees"] = (origin_pid in printed) if printed else None
    result["failed_before_packet"] = False
    lineage_text = "lineage ok" if result["lineage_ok"] else "LINEAGE WRONG"
    if op is None:
        noisy = [e for e in events if e["pid"] == origin_pid and e["kind"] in CALLS + ("SOCKET",)]
        ok = origin_pid is not None and not noisy and result["lineage_ok"] and not from_pid
        result["verdict"] = ("ATTRIBUTED: no network call by the silent child; " + lineage_text if ok
                             else f"CHECK: silent child pid={origin_pid} calls={len(noisy)} "
                                  f"packets={len(from_pid)}; {lineage_text}")
        return result
    if origin_pid is None:
        result["verdict"] = "NOT SEEN: no process with the expected lineage"
    elif not result["lineage_ok"]:
        result["verdict"] = f"CHECK: LINEAGE WRONG (pid {origin_pid}, parent {parent})"
    elif len(full) > 1:
        result["verdict"] = f"AMBIGUOUS: {len(full)} sound calls match the full destination"
    elif not full and len(low) > 1:
        result["verdict"] = (f"PARTIAL and AMBIGUOUS: {len(low)} low-byte candidates; the trace "
                             f"has no full port")
    elif chosen is None:
        problems_seen = sorted({d for c in result["observed_calls_to_destination"] for d in c["defects"]})
        result["verdict"] = (
            "OBSERVED, NOT CALIBRATED: " + "; ".join(problems_seen) if reaching else
            f"NOT SEEN to the intended destination ({len(result['calls_to_other_destinations'])} "
            f"calls elsewhere, {len(elsewhere)} from other pids)")
    else:
        got = outcome_of(chosen)
        what = (f"{op} {addr or chosen['addr']}:{chosen['port']} -> {got} "
                f"(errno {chosen['errno']} {ERRNO.get(chosen['errno'], '?')})")

        def no_packet_failure(label):
            if to_dest or to_addr:
                return (f"CHECK: {label}, but {len(to_dest) + len(to_addr)} packets to the "
                        f"destination: {what}")
            if loss is None or loss["dropped"]:
                return f"FAILED, NO-PACKET UNVERIFIED ({loss_text}): {what}"
            result["failed_before_packet"] = True
            return f"ATTRIBUTED: {label} before a packet ({loss_text}): {what}"

        if chosen.get("width") == "low-byte":
            result["verdict"] = (f"PARTIAL (port low byte only): {what}; {len(to_dest) + len(to_addr)} "
                                 f"packets to it, {loss_text}")
        elif outcome == "connects":
            result["verdict"] = (
                f"ATTRIBUTED: connected, {len(from_pid)} packets from the pid: {what}"
                if got in ("ok", "in progress") and from_pid else
                f"CHECK: {got} but no packet from the pid ({loss_text}): {what}"
                if got in ("ok", "in progress") else
                f"OBSERVED, NOT CALIBRATED: expected a connection: {what}")
        elif outcome == "fails":
            result["verdict"] = (no_packet_failure("failed") if got == "failed" else
                                 f"OBSERVED, NOT A FAILURE: {what}")
        else:   # "fails or sends": a live send and a pre-packet failure are different results
            result["verdict"] = (
                no_packet_failure("failed (pre-packet failure)") if got == "failed" else
                f"ATTRIBUTED: live send, {len(sent)} packets to the destination: {what}"
                if got == "ok" and sent else
                f"CHECK: send returned OK but no packet to the destination ({loss_text}): {what}"
                if got == "ok" else f"OBSERVED, NOT CALIBRATED: {what}")
    if elsewhere:
        result["verdict"] += f"; intended destination also seen from pids {sorted({e['pid'] for e in elsewhere})}"
    return result


results = [judge(key) for key in EXPECT]
fallback_fields = ("time of day (microseconds), call name, file descriptor, errno, process "
                   "name and thread id (joins DTrace's tid); socket family only for AF_INET "
                   "(AF_INET6 shows as UNKNOWN); no pid, no parent, no destination")
summary = {
    "sip": sip,
    "evidence_integrity": integrity,
    "observer": {"ready": observer_ready, "records": observer_lines, "port_width": widths,
                 "port_inconsistent": inconsistent[:5],
                 "unmatched_returns": len(unpaired_returns),
                 "unmatched_return_examples": unpaired_returns[:5],
                 "stderr_lines": len(dtrace_err),
                 "drops": drops[:10], "probe_errors": len(probe_errors),
                 "probe_error_examples": probe_errors[:5]},
    "fallback": {"records_of_interest": len(fs_rows), "fields": fallback_fields},
    "capture": {"snapshots": snapshots, "answered": sum(1 for s in snapshots if "dropped" in s)},
    "controls": results,
}
(EVID / "calibration.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
lineage_pids = {r.get("control_pid_from_kernel") for r in results}
(EVID / "dtrace-of-interest.txt").write_text(
    "".join(e["line"] + "\n" for e in events if is_control(e["name"]) or e.get("ppid") in lineage_pids),
    encoding="utf-8")
interest = lineage_pids | {r.get("origin_pid_from_kernel") for r in results}
(EVID / "procs-of-interest.txt").write_text(
    "".join(l for l in lines(RAW / "procs.log")
            if len(l.split()) > 2 and l.split()[1].isdigit() and int(l.split()[1]) in interest),
    encoding="utf-8")

out = ["# Observer calibration", "", f"Runner: {sip}",
       f"Syscall observer (DTrace): ready={observer_ready}, records={observer_lines}, port width "
       f"{widths or '-'}, drop reports={len(drops)}, probe errors={len(probe_errors)}, "
       f"returns matching no call={len(unpaired_returns)}, contradictory port records="
       f"{len(inconsistent)}",
       f"Evidence: analysed {analysed}, archived {archived}; earlier analysis records {prior}; "
       f"drain {drain or 'not recorded'}",
       f"Evidence problems: {problems or 'none'}",
       f"Fallback (fs_usage -f network): {len(fs_rows)} records of control processes; fields: "
       f"{fallback_fields}",
       f"Capture counters answered: {summary['capture']['answered']} of {len(snapshots)}", ""]
for r in results:
    out.append(f"## {r['control']}")
    out += [f"- {k}: {v}" for k, v in r.items() if k != "control"]
    out.append("")
(EVID / "calibration.md").write_text("\n".join(out) + "\n", encoding="utf-8")
print("\n".join(out))

if ANNOTATE:
    def notice(title, text):
        print(f"::notice title={title}::{text.replace('%', ' pct').replace(chr(10), ' ')}")
    notice("Observer", f"{sip}; dtrace ready={observer_ready} records={observer_lines} port width "
                       f"{widths} drops={len(drops)} probe errors={len(probe_errors)}; evidence "
                       f"problems {problems or 'none'}; fallback records={len(fs_rows)}; capture "
                       f"answered {summary['capture']['answered']}/{len(snapshots)}")
    for r in results:
        call = r.get("intended_call") or {}
        notice(r["control"].replace("/", " "),
               f"{r.get('verdict')} | pid {r.get('origin_pid_from_kernel')} parent "
               f"{r.get('origin_parent_from_kernel')} (ctl {r.get('control_pid_from_kernel')}) "
               f"table {r.get('process_table_agrees')} | loss {r.get('capture_loss')} | "
               f"fallback {r.get('fallback_join')} | t {call.get('t', '-')}")
