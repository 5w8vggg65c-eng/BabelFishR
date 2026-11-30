# Observer calibration (synthetic controls)

Run by `.github/workflows/macos-observer-calibration.yml` on a fresh
GitHub-hosted Apple Silicon runner, when the tip commit says
`[calibrate macOS observer]`. No installer and no BabelFishR: it measures
whether the observers can attribute network attempts that fail before any
packet leaves, which the packet capture and resolver log of
`tools/offline-verification` cannot see (runs 12 and 13: a child's direct
IPv6 connect, a raw multicast DNS send, a child's direct IPv4 connect during
an outage). SIP stays enabled.

- `observe.d` (DTrace, the observer under test): `socket`, `connect`,
  `connectx`, `sendto` and `sendmsg` with pid, parent pid, name, the
  destination copied from the call and its errno, plus process exec/exit.
- `fs_usage -f network` (read-only kernel-trace fallback), run alongside so
  the fields it can establish are measured on the same events.
- `tcpdump` on pktap with process metadata and per-window drop counters,
  and a 0.2 s process table (an independent pid -> parent record).

Controls (`run.sh`), each with a unique destination port: a working TCP
connection from a child (before and after the outage); a silent child; a
child's IPv6 connect; the control's multicast DNS datagram; the same IPv6
connect from an ad hoc hardened-runtime child (signed like the packaged app)
and from a Python child; and, with the interface down (bounded: a watchdog
restores it after 60 s), a child's IPv4 connect alongside an unrelated
origin's. `analyze.py` judges each from the kernel's records and the
capture; a control's own printout is only a cross-check.

Ports are recorded in full (`port=`) with their two raw bytes (`ph=`,
`pl=`). Calibration run 1 (420fdd3, run 46341034116) recorded only the low
byte; `analyze.py` reports such a trace as PARTIAL, never as a full match.
The origin is found by exec lineage (a re-exec, such as the Python child
becoming "Python", keeps its pid), and the fallback is joined to the matched
call by thread id. The observers are stopped and drained before their output
is copied (`observer-drain.txt`); the analysis reports any difference between
the archived and analysed trace, and the runner's SIP state.
`test_analyze.py` runs offline regressions on synthetic records.
