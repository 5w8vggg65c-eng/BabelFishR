#!/bin/bash
# Observer calibration on a disposable macOS runner: synthetic controls only,
# no BabelFishR. Run by .github/workflows/macos-observer-calibration.yml.
#
#   run.sh all   build the controls, record the environment, self-test DTrace,
#                start the observers, run the controls (with a bounded network
#                outage), stop the observers
#
# Observers, all started before the first control:
#   DTrace (observe.d): network system calls with pid, parent, name,
#     destination and errno, from the kernel - the observer under test;
#   fs_usage -f network: the read-only kernel-trace fallback, run alongside
#     so the fields it can establish are measured on the same events;
#   tcpdump on pktap with process metadata (-k), with its counters per
#     window (SIGINFO): whether a packet left;
#   a process table every 0.2 s: an independent pid -> parent record.
#
# Each control runs between "ctl-NAME-start" and "ctl-NAME-end" marks
# (timeline.tsv, and a marker datagram from bfrcal-mark). Destinations use a
# unique port per control (40002...40008) so the kernel's record of the
# destination identifies the attempt without reading the control's output.
# SIP stays enabled; nothing here changes it.
set -u
H="$(cd "$(dirname "$0")" && pwd)"
EVID="${EVIDENCE:?}"
RAW="$RUNNER_TEMP/observer-raw"
CAL="$RUNNER_TEMP/observer-bin"
STATE="$EVID/state.env"
mkdir -p "$EVID" "$RAW" "$CAL"

now() { perl -MTime::HiRes=time -e 'printf "%.6f\n", time'; }
say() { printf '%s %s\n' "$(now)" "$*" | tee -a "$EVID/run-log.txt"; }
mark() {
  printf '%s\t%s\n' "$(now)" "$1" >> "$EVID/timeline.tsv"
  "$CAL/bfrcal-mark" udp 192.0.2.1 9 "MARK $1" >/dev/null 2>&1 || true
  say "MARK $1"
}
remember() { echo "$1=$2" >> "$STATE"; }
loss() {   # tcpdump's counters now (it answers SIGINFO on stderr)
  printf 'STATS-REQUEST %s %s\n' "$(now)" "$1" >> "$RAW/tcpdump.err"
  sudo -n pkill -INFO -x tcpdump
  sleep 0.3
}

build() {
  clang -O2 -Wall -o "$CAL/bfrcal-ctl" "$H/../offline-verification/bfrcal.c"
  local n
  for n in bfrcal-child bfrcal-mark bfrcal-other bfrcal-quiet bfrcal-hard; do
    cp "$CAL/bfrcal-ctl" "$CAL/$n"
  done
  # Signed like the packaged app: ad hoc, hardened runtime (flags adhoc,runtime).
  codesign -s - -f -o runtime "$CAL/bfrcal-hard"
  PYBIN="$(python3 -c 'import os, sys; print(os.path.realpath(sys.executable))')"
  remember PYBIN "$PYBIN"
  for n in bfrcal-ctl bfrcal-child bfrcal-other bfrcal-quiet bfrcal-hard "$PYBIN"; do
    echo "== $n"
    codesign -dv "$( [ -x "$n" ] && echo "$n" || echo "$CAL/$n" )" 2>&1 \
      | grep -E '^(Executable|Identifier|CodeDirectory|Signature|Runtime)'
  done > "$EVID/controls-signing.txt" 2>&1
}

environment() {
  local iface
  iface="$(route -n get default 2>/dev/null | awk '/interface:/{print $2}')"
  remember IFACE "$iface"
  {
    sw_vers; uname -a; sysctl -n machdep.cpu.brand_string hw.model 2>/dev/null
    echo "runner: ${RUNNER_NAME:-} ${ImageOS:-} ${ImageVersion:-}"
    echo "== csrutil status"; csrutil status 2>&1
    echo "default route interface: $iface"; ifconfig "$iface" 2>&1 | grep -E 'inet |inet6 |status'
    echo "== IPv6 default route"; route -n get -inet6 default 2>&1 | head -4
    tcpdump --version 2>&1 | head -2
    echo "python: $(python3 --version 2>&1)"
    echo "timezone: $(date +%z)"
    echo "bpf buffer limit: $(sudo -n sysctl -w debug.bpf_maxbufsize=16777216 2>&1)"
  } > "$EVID/environment.txt" 2>&1
}

dtrace_selftest() {   # can the supported syscall observer run here, with SIP on?
  {
    echo "== dtrace -V"; sudo -n dtrace -V; echo "exit $?"
    echo "== BEGIN only"
    sudo -n dtrace -q -n 'BEGIN { printf("dtrace self-test ok\n"); exit(0); }'; echo "exit $?"
    echo "== the probes observe.d uses"
    sudo -n dtrace -l -n 'syscall::socket:entry' -n 'syscall::connect*:entry' \
      -n 'syscall::sendto*:entry' -n 'syscall::sendmsg*:entry' -n 'proc:::exec-success' \
      -n 'proc:::exit'; echo "exit $?"
    echo "== compile observe.d"; sudo -n dtrace -Z -e -s "$H/observe.d"; echo "exit $?"
  } > "$EVID/dtrace-selftest.txt" 2>&1
}

start_observers() {
  sudo -n tcpdump -n -tt -l -i pktap,all -k -B 16384 > "$RAW/packets.txt" 2>> "$RAW/tcpdump.err" &
  sudo -n dtrace -Z -q -s "$H/observe.d" -o "$RAW/dtrace.out" 2>> "$RAW/dtrace.err" &
  sudo -n fs_usage -w -f network > "$RAW/fs_usage.out" 2>> "$RAW/fs_usage.err" &
  ( while :; do t=$(now); ps -axo pid=,ppid=,comm= | sed "s|^|$t |"; sleep 0.2; done ) \
    > "$RAW/procs.log" 2>&1 &
  remember PS_LOOP "$!"
  local i
  for i in $(seq 1 30); do
    grep -q '^READY' "$RAW/dtrace.out" 2>/dev/null && break
    sleep 1
  done
  {
    pgrep -x tcpdump > /dev/null && echo "tcpdump: running" || echo "tcpdump: NOT RUNNING"
    pgrep -x fs_usage > /dev/null && echo "fs_usage: running" || echo "fs_usage: NOT RUNNING"
    if grep -q '^READY' "$RAW/dtrace.out" 2>/dev/null; then
      echo "dtrace observer: running (READY after ${i} s)"
    else
      echo "dtrace observer: NOT RUNNING"; head -20 "$RAW/dtrace.err" | sed 's/^/  dtrace: /'
    fi
  } >> "$EVID/environment.txt"
  sleep 2
  mark "observers-started"
  loss observers-started
}

ctl() {   # ctl NAME COMMAND...: one control between its marks, output kept
  local name="$1"; shift
  mark "ctl-$name-start"
  loss "$name-before"
  "$@" > "$EVID/control-$name.txt" 2>&1
  echo "exit status $?" >> "$EVID/control-$name.txt"
  sleep 1
  loss "$name-after"
  mark "ctl-$name-end"
  sleep 1
}

restore_network() {   # bring the interface back (safe to repeat)
  sudo -n ifconfig "$IFACE" up
  sudo -n ipconfig set "$IFACE" DHCP
}

controls() {
  # shellcheck disable=SC1090
  . "$STATE"
  local ifaddr wd i
  ifaddr="$(ipconfig getifaddr "$IFACE")"
  mark "controls-start (network up)"
  # Harmless working positive: a child's TCP connection to example.com:80.
  ctl positive-child "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" tcp example.com 80 3000
  # Silent child: a child that makes no network call at all.
  ctl silent-child "$CAL/bfrcal-ctl" spawn 5 "$CAL/bfrcal-quiet"
  # Gap 1: a child's direct IPv6 connect (the runner has no IPv6 route).
  ctl ipv6-child "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" tcp 2001:db8::1 40002 3000
  # Gap 2: a raw multicast DNS datagram, sent by the control itself.
  ctl mcast "$CAL/bfrcal-ctl" mcast "$ifaddr"
  # App-like: the same IPv6 connect from an ad hoc, hardened-runtime child.
  ctl ipv6-hardened "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-hard" tcp 2001:db8::1 40006 3000
  # App-like: the same IPv6 connect from a Python child (the app is Python).
  ctl ipv6-python "$CAL/bfrcal-ctl" spawn 10 "$PYBIN" -c "import os, socket, sys
s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM); s.settimeout(3)
try:
    s.connect(('2001:db8::1', 40008)); print(f'python[{os.getpid()}] tcp 2001:db8::1:40008 -> connected')
except OSError as e:
    print(f'python[{os.getpid()}] tcp 2001:db8::1:40008 -> not connected: {e.strerror} (errno {e.errno})'); sys.exit(1)"
  mark "controls-network-up-end"

  # Gap 3: a child's direct IPv4 connect during an outage, with an unrelated
  # origin (not a child of the control) connecting at the same time. The
  # outage is bounded: a watchdog restores the interface after 60 s.
  mark "outage-down $IFACE"
  ( sleep 60; sudo -n ifconfig "$IFACE" up; sudo -n ipconfig set "$IFACE" DHCP ) &
  wd=$!
  sudo -n ifconfig "$IFACE" down
  sleep 2
  ifconfig "$IFACE" | grep -E 'flags|inet ' > "$EVID/outage-interface-down.txt" 2>&1
  mark "ctl-outage-ipv4-start"
  loss outage-ipv4-before
  "$CAL/bfrcal-other" tcp 192.0.2.1 40005 2000 > "$EVID/control-outage-unrelated.txt" 2>&1 &
  local other=$!
  "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" tcp 192.0.2.1 40003 2000 \
    > "$EVID/control-outage-ipv4-child.txt" 2>&1
  echo "exit status $?" >> "$EVID/control-outage-ipv4-child.txt"
  wait "$other"; echo "exit status $?" >> "$EVID/control-outage-unrelated.txt"
  sleep 1
  loss outage-ipv4-after
  mark "ctl-outage-ipv4-end"
  mark "outage-up $IFACE"
  restore_network
  kill "$wd" 2>/dev/null
  for i in $(seq 1 20); do
    sleep 3
    "$CAL/bfrcal-ctl" dns example.com >> "$EVID/outage-restore-checks.txt" 2>&1 && break
  done
  ifconfig "$IFACE" | grep -E 'flags|inet ' > "$EVID/outage-interface-up.txt" 2>&1
  mark "outage-restored (after $i checks)"
  # The positive again, after the outage: the observer is still live.
  ctl positive-after "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" tcp example.com 80 3000
  mark "controls-end"
}

stop_observers() {
  # shellcheck disable=SC1090
  . "$STATE"
  mark "observers-stopping"
  loss observers-stopping
  sleep 2
  # SIGTERM for DTrace: started in the background of this non-interactive
  # script, it inherits SIGINT ignored and keeps it so (calibration run 2:
  # "STILL RUNNING after 30 s"); SIGTERM is not ignored and stops it cleanly.
  sudo -n pkill -TERM -x dtrace
  sudo -n pkill -INT -x fs_usage
  sudo -n pkill -INT -x tcpdump
  [ -n "${PS_LOOP:-}" ] && kill "$PS_LOOP" 2>/dev/null
  # Drain: copy only once each observer has exited and flushed (calibration
  # run 1 copied DTrace's output 4 s after the signal and archived 131 fewer
  # records than it analysed). A copy made while one still runs is partial,
  # and observer-drain.txt says so.
  local name i
  : > "$EVID/observer-drain.txt"
  for name in dtrace fs_usage tcpdump; do
    for i in $(seq 1 60); do pgrep -x "$name" > /dev/null || break; sleep 0.5; done
    if pgrep -x "$name" > /dev/null; then
      echo "$name: STILL RUNNING after 30 s - its copy is PARTIAL" >> "$EVID/observer-drain.txt"
    else
      echo "$name: exited (drained)" >> "$EVID/observer-drain.txt"
    fi
  done
  cp "$RAW/dtrace.out" "$EVID/dtrace.out" 2>/dev/null
  cp "$RAW/dtrace.err" "$EVID/dtrace-stderr.txt" 2>/dev/null
  cp "$RAW/tcpdump.err" "$EVID/tcpdump-stderr.txt" 2>/dev/null
  cp "$RAW/fs_usage.out" "$EVID/fs_usage.out" 2>/dev/null
  cp "$RAW/fs_usage.err" "$EVID/fs_usage-stderr.txt" 2>/dev/null
  for name in dtrace.out fs_usage.out; do
    echo "copied $name: $(grep -c . "$EVID/$name" 2>/dev/null) lines, sha256 $(shasum -a 256 "$EVID/$name" 2>/dev/null | awk '{print $1}')" \
      >> "$EVID/observer-drain.txt"
  done
  ls -la "$RAW" > "$EVID/raw-listing.txt" 2>&1
}

all() {
  build
  environment
  dtrace_selftest
  start_observers
  controls
  stop_observers
}

"$@"
