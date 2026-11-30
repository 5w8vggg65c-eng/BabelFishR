"""Judge the observer calibration: for each control, what each observer saw.

usage: python3 analyze.py EVIDENCE_DIR RAW_DIR [--annotate]

For every control window (timeline.tsv "ctl-NAME-start" .. "ctl-NAME-end"):

- the syscall observer (DTrace, dtrace.out): the expected process's records -
  pid, parent pid and name as the kernel gave them, the operation, the
  destination copied from the call's arguments, the return value and errno;
- lineage: the control (bfrcal-ctl) is found by its own EXEC record in the
  window, the child by an EXEC record whose parent is that control; an
  unrelated origin must NOT have the control as its parent;
- the process table (procs.log, every 0.2 s): the same pid -> parent pair,
  recorded independently, when the process lived long enough to be sampled;
- the packet capture: packets the capture attributes to that pid, and
  packets to the intended destination (address and unique port), with the
  capture's own loss counters for the window;
- the fallback (fs_usage -f network): which of the same calls it recorded,
  and which fields it can establish;
- the control's own printout: a cross-check only (pid and error text).

Writes calibration.json, calibration.md, and the scoped extracts
dtrace-of-interest.txt, fs_usage-of-interest.txt, packets-of-interest.txt,
procs-of-interest.txt. --annotate prints the headline per control as GitHub
notices.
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

ERRNO = {0: "OK", 36: "EINPROGRESS", 49: "EADDRNOTAVAIL", 50: "ENETDOWN",
         51: "ENETUNREACH", 60: "ETIMEDOUT", 61: "ECONNREFUSED", 64: "EHOSTDOWN",
         65: "EHOSTUNREACH"}
ERRTEXT = {65: "No route to host", 51: "Network is unreachable", 50: "Network is down"}
CONTROL_NAMES = ("bfrcal-ctl", "bfrcal-child", "bfrcal-other", "bfrcal-quiet",
                 "bfrcal-hard", "bfrcal-mark", "python")

#: name -> (expected origin name, relation to bfrcal-ctl, operation, family,
#:          address, port, expected outcome)
EXPECT = {
    "positive-child": ("bfrcal-child", "child", "connect", 2, None, 80, "connects"),
    "silent-child": ("bfrcal-quiet", "child", None, None, None, None, "no call"),
    "ipv6-child": ("bfrcal-child", "child", "connect", 30, "2001:db8::1", 40002, "fails"),
    "mcast": ("bfrcal-ctl", "self", "sendto", 2, "224.0.0.251", 5353, "fails or sends"),
    "ipv6-hardened": ("bfrcal-hard", "child", "connect", 30, "2001:db8::1", 40006, "fails"),
    "ipv6-python": ("python", "child", "connect", 30, "2001:db8::1", 40008, "fails"),
    "outage-ipv4/child": ("bfrcal-child", "child", "connect", 2, "192.0.2.1", 40003, "fails"),
    "outage-ipv4/unrelated": ("bfrcal-other", "not-child", "connect", 2, "192.0.2.1", 40005, "fails"),
    "positive-after": ("bfrcal-child", "child", "connect", 2, None, 80, "connects"),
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


def norm6(text):
    """Compact an IPv6 address printed as eight groups of four hex digits."""
    try:
        import ipaddress
        return str(ipaddress.IPv6Address(text))
    except ValueError:
        return text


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

# --- the syscall observer -----------------------------------------------------------
events = []
pending = {}                     # tid -> the call awaiting its RET
lineage = {}                     # pid -> (ppid, name, t) from EXEC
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
    except ValueError:
        continue
    if kind == "EXEC":
        lineage.setdefault(int(fields["pid"]), (int(fields["ppid"]), fields.get("name", ""), t))
        events.append({"kind": kind, "t": t, "pid": int(fields["pid"]), "ppid": int(fields["ppid"]),
                       "name": fields.get("name", ""), "line": raw.strip()})
    elif kind in ("CONNECT", "SENDTO", "SENDMSG", "CONNECTX", "SOCKET", "OTHER"):
        event = {"kind": kind, "t": t, "pid": int(fields["pid"]), "ppid": int(fields["ppid"]),
                 "tid": fields.get("tid"), "name": fields.get("name", ""),
                 "fam": int(fields["fam"]) if "fam" in fields else (
                     int(fields["domain"]) if "domain" in fields else None),
                 "port": int(fields["port"]) if "port" in fields else None,
                 "addr": fields.get("addr"), "errno": None, "ret": None, "line": raw.strip()}
        if event["addr"] and ":" in event["addr"]:
            event["addr"] = norm6(event["addr"])
        if kind == "SOCKET":
            event["ret"], event["errno"] = int(fields.get("ret", "0")), int(fields.get("errno", "0"))
        elif kind != "OTHER":
            pending[event["tid"]] = event
        events.append(event)
    elif kind == "RET":
        event = pending.pop(fields.get("tid"), None)
        if event is not None:
            event["ret"], event["errno"] = int(fields.get("ret", "0")), int(fields.get("errno", "0"))
            event["ret_t"] = t
            event["line"] += " | " + raw.strip()
observer_ready = any(l.startswith("READY") for l in lines(RAW / "dtrace.out"))
dtrace_err = [l.rstrip("\n") for l in lines(RAW / "dtrace.err")]
drops = [l for l in dtrace_err if "drop" in l.lower()]
probe_errors = [l for l in dtrace_err if "error on enabled probe" in l]

# --- the process table (independent pid -> parent) ------------------------------------
table = {}                       # pid -> set of (ppid, comm)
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
    head = raw.split(" ", 1)[0]
    try:
        t = float(head)
    except ValueError:
        continue
    proc, eproc, flow = PROC.search(raw), EPROC.search(raw), FLOW.search(raw)
    names = [m.group(1) for m in (proc, eproc) if m]
    pids = [int(m.group(2)) for m in (proc, eproc) if m]
    interesting = any(n.startswith(CONTROL_NAMES) for n in names) or any(
        a in raw for a in ("2001:db8::1", "224.0.0.251", "192.0.2.1."))
    if not interesting:
        continue
    packets.append({"t": t, "names": names, "pids": pids, "line": raw.rstrip("\n"),
                    "dst": (flow.group(3), int(flow.group(4))) if flow else None,
                    "src": (flow.group(1), int(flow.group(2))) if flow else None})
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
fs_rows = []
for raw in lines(RAW / "fs_usage.out"):
    found = FS.match(raw.rstrip("\n"))
    if not found or not found.group(4).startswith(CONTROL_NAMES):
        continue
    errno = re.search(r"\[\s*(\d+)\]", found.group(3))
    fd = re.search(r"\bF=(\d+)", found.group(3))
    fs_rows.append({"tod": found.group(1), "call": found.group(2), "name": found.group(4),
                    "thread": found.group(5), "errno": int(errno.group(1)) if errno else 0,
                    "fd": fd.group(1) if fd else None, "line": raw.rstrip("\n")})
(EVID / "fs_usage-of-interest.txt").write_text("".join(r["line"] + "\n" for r in fs_rows),
                                              encoding="utf-8")
# fs_usage prints the local time of day: the runner's offset is in environment.txt.
offset = next((re.search(r"timezone: ([+-])(\d\d)(\d\d)", l) for l in lines(EVID / "environment.txt")
               if l.startswith("timezone: ")), None)
zone = (dt.timezone(dt.timedelta(hours=int(offset.group(2)), minutes=int(offset.group(3)))
                    * (1 if offset.group(1) == "+" else -1))
        if offset else dt.timezone.utc)
day = dt.datetime.fromtimestamp(marks[0][0], zone).date() if marks else None


def fs_time(tod):
    if day is None:
        return None
    clock = dt.datetime.strptime(tod, "%H:%M:%S.%f").time()
    return dt.datetime.combine(day, clock, zone).timestamp()


# --- per control ---------------------------------------------------------------------------
def in_window(t, w):
    return w[0] <= t <= w[1] + 0.5


def judge(key):
    origin, relation, op, fam, addr, port, outcome = EXPECT[key]
    wname = key.split("/")[0]
    w = windows.get(wname)
    result = {"control": key, "expected": {"origin": origin, "relation": relation, "op": op,
                                           "family": fam, "address": addr, "port": port,
                                           "outcome": outcome}}
    if w is None:
        result["verdict"] = "NOT RUN (no window)"
        return result
    result["window"] = [utc(w[0]), utc(w[1])]
    ctl_exec = [e for e in events if e["kind"] == "EXEC" and e["name"] == "bfrcal-ctl"
                and in_window(e["t"], w)]
    ctl_pid = ctl_exec[0]["pid"] if ctl_exec else None
    result["control_pid_from_kernel"] = ctl_pid
    # The origin: by name (python shows as its interpreter's name), from the kernel.
    candidates = [e for e in events if e["kind"] == "EXEC" and in_window(e["t"], w)
                  and e["name"].startswith(origin)]
    if relation == "self":
        candidates = ctl_exec
    calls = [e for e in events if e["kind"] in ("CONNECT", "SENDTO", "SENDMSG", "CONNECTX")
             and in_window(e["t"], w) and e["name"].startswith(origin)
             and (port is None or e["port"] == port)]
    origin_pid = calls[0]["pid"] if calls else (candidates[0]["pid"] if candidates else None)
    result["origin_pid_from_kernel"] = origin_pid
    exec_row = next((e for e in events if e["kind"] == "EXEC" and e["pid"] == origin_pid), None)
    parent = exec_row["ppid"] if exec_row else (calls[0]["ppid"] if calls else None)
    result["origin_parent_from_kernel"] = parent
    if relation == "child":
        result["lineage_ok"] = bool(ctl_pid and parent == ctl_pid)
    elif relation == "not-child":
        result["lineage_ok"] = bool(parent is not None and parent != ctl_pid
                                    and lineage.get(parent, (0, ""))[1] != "bfrcal-ctl")
        result["origin_parent_name"] = lineage.get(parent, (0, "?"))[1]
    else:
        result["lineage_ok"] = origin_pid == ctl_pid and ctl_pid is not None
    seen = table.get(origin_pid, set()) if origin_pid else set()
    result["process_table"] = (sorted(f"ppid {pp} {comm}" for pp, comm in seen)
                               if seen else "not sampled (process shorter-lived than 0.2 s?)")
    result["process_table_agrees"] = (None if not seen else any(pp == parent for pp, _ in seen))
    own_calls = [e for e in events if e["pid"] == origin_pid and e["kind"] != "EXEC"] \
        if origin_pid else []
    result["syscall_records"] = [{"t": utc(e["t"]), "kind": e["kind"], "family": e["fam"],
                                  "dest": f"{e['addr']}:{e['port']}" if e.get("addr") else None,
                                  "ret": e["ret"], "errno": e["errno"],
                                  "errno_name": ERRNO.get(e["errno"], str(e["errno"]))
                                  if e["errno"] is not None else None}
                                 for e in own_calls][:8]
    target = [e for e in calls if (addr is None or e["addr"] == addr)]
    result["intended_call"] = (
        {"t": utc(target[0]["t"]), "pid": target[0]["pid"], "ppid": target[0]["ppid"],
         "name": target[0]["name"], "op": target[0]["kind"].lower(),
         "dest": f"{target[0]['addr']}:{target[0]['port']}", "family": target[0]["fam"],
         "ret": target[0]["ret"], "errno": target[0]["errno"],
         "errno_name": ERRNO.get(target[0]["errno"], str(target[0]["errno"]))
         if target[0]["errno"] is not None else None} if target else None)
    # Packets: from the origin's pid in the window, and to the intended destination port.
    from_pid = [p for p in packets if origin_pid in p["pids"] and in_window(p["t"], w)]
    to_dest = [p for p in packets if in_window(p["t"], w) and p["dst"] and port is not None
               and p["dst"][1] == port and (addr is None or p["dst"][0] == addr)]
    result["packets_from_origin"] = len(from_pid)
    result["packets_to_destination"] = len(to_dest)
    result["packet_examples"] = [p["line"][:200] for p in (from_pid or to_dest)][:3]
    result["capture_loss"] = window_loss(wname)
    # The fallback.
    fs = [r for r in fs_rows if r["name"].startswith(origin[:15])
          and (lambda ft: ft is not None and in_window(ft, w))(fs_time(r["tod"]))]
    result["fallback_records"] = [f"{r['tod']} {r['call']} F={r['fd']} errno={r['errno']} "
                                  f"{r['name']}.{r['thread']}" for r in fs][:6]
    # The printout, as a cross-check only.
    out_path = EVID / OUTPUT.get(key, f"control-{wname}.txt")
    text = out_path.read_text(errors="replace") if out_path.exists() else ""
    printed = [int(p) for p in re.findall(r"\[(\d+)\] (?:tcp|mdns|udp|dns)", text)]
    result["printout"] = [l for l in text.splitlines() if l and not l.startswith("exit")][:3]
    result["printout_pid_agrees"] = (origin_pid in printed) if printed else None
    # Verdict.
    call = result["intended_call"]
    if op is None:
        noisy = [e for e in own_calls if e["kind"] in ("CONNECT", "SENDTO", "SENDMSG",
                                                       "CONNECTX", "SOCKET")]
        result["verdict"] = ("ATTRIBUTED: no network call by the silent child"
                             if origin_pid and not noisy and result["lineage_ok"] and not from_pid
                             else f"CHECK: silent child pid={origin_pid} calls={len(noisy)} "
                                  f"packets={len(from_pid)} lineage_ok={result['lineage_ok']}")
    elif call is None:
        result["verdict"] = "NOT SEEN by the syscall observer"
    else:
        immediate_failure = call["errno"] not in (None, 0, 36)
        result["failed_before_packet"] = (immediate_failure and not to_dest
                                          and not [p for p in from_pid if p["dst"]
                                                   and p["dst"][1] == port])
        what = (f"{call['op']} {call['dest']} errno {call['errno']} ({call['errno_name']})")
        lineage_text = "lineage ok" if result["lineage_ok"] else "LINEAGE WRONG"
        if outcome == "connects":
            ok = call["errno"] in (0, 36) and from_pid
            result["verdict"] = (f"{'ATTRIBUTED' if ok and result['lineage_ok'] else 'CHECK'}: "
                                 f"{what}; {len(from_pid)} packets; {lineage_text}")
        else:
            result["verdict"] = (f"{'ATTRIBUTED' if result['lineage_ok'] else 'CHECK'}: {what}; "
                                 f"{'failed before a packet' if result['failed_before_packet'] else f'{len(to_dest)} packets to it'}; "
                                 f"{lineage_text}")
    return result


results = [judge(key) for key in EXPECT]
fallback_fields = ("time of day (microseconds), call name, file descriptor, errno, process "
                   "name and thread id; no pid, no parent, no destination address or port")
summary = {
    "observer": {"ready": observer_ready, "records": observer_lines,
                 "stderr_lines": len(dtrace_err), "drops": drops[:10],
                 "probe_errors": len(probe_errors), "probe_error_examples": probe_errors[:5]},
    "fallback": {"records_of_interest": len(fs_rows), "fields": fallback_fields},
    "capture": {"snapshots": snapshots,
                "answered": sum(1 for s in snapshots if "dropped" in s)},
    "controls": results,
}
(EVID / "calibration.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
(EVID / "dtrace-of-interest.txt").write_text(
    "".join(e["line"] + "\n" for e in events if e["name"].startswith(CONTROL_NAMES)
            or e.get("ppid") in {r.get("control_pid_from_kernel") for r in results}),
    encoding="utf-8")
interest_pids = {r.get("origin_pid_from_kernel") for r in results} | \
    {r.get("control_pid_from_kernel") for r in results}
(EVID / "procs-of-interest.txt").write_text(
    "".join(l for l in lines(RAW / "procs.log")
            if len(l.split()) > 2 and l.split()[1].isdigit() and int(l.split()[1]) in interest_pids),
    encoding="utf-8")

out = ["# Observer calibration", "",
       f"Syscall observer (DTrace): ready={observer_ready}, records={observer_lines}, "
       f"stderr lines={len(dtrace_err)}, drop reports={len(drops)}, probe errors={len(probe_errors)}",
       f"Fallback (fs_usage -f network): {len(fs_rows)} records of control processes; fields: "
       f"{fallback_fields}",
       f"Capture counters answered: {summary['capture']['answered']} of {len(snapshots)}", ""]
for r in results:
    out.append(f"## {r['control']}")
    for key in ("expected", "window", "verdict", "intended_call", "control_pid_from_kernel",
                "origin_pid_from_kernel", "origin_parent_from_kernel", "origin_parent_name",
                "lineage_ok", "process_table", "process_table_agrees", "failed_before_packet",
                "packets_from_origin", "packets_to_destination", "capture_loss",
                "syscall_records", "fallback_records", "printout", "printout_pid_agrees",
                "packet_examples"):
        if key in r:
            out.append(f"- {key}: {r[key]}")
    out.append("")
(EVID / "calibration.md").write_text("\n".join(out) + "\n", encoding="utf-8")
print("\n".join(out))

if ANNOTATE:
    def notice(title, text):
        print(f"::notice title={title}::{text.replace('%', ' pct').replace(chr(10), ' ')}")
    notice("Observer", f"dtrace ready={observer_ready} records={observer_lines} drops={len(drops)} "
                       f"probe errors={len(probe_errors)}; fallback records={len(fs_rows)}; "
                       f"capture counters answered {summary['capture']['answered']}/{len(snapshots)}")
    for r in results:
        call = r.get("intended_call") or {}
        notice(r["control"].replace("/", " "),
               f"{r.get('verdict')} | pid {r.get('origin_pid_from_kernel')} parent "
               f"{r.get('origin_parent_from_kernel')} (ctl {r.get('control_pid_from_kernel')}) "
               f"table {r.get('process_table_agrees')} | loss {r.get('capture_loss')} | "
               f"fallback {len(r.get('fallback_records', []))} | t {call.get('t', '-')}")
