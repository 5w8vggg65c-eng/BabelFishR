#!/bin/bash
# Packaged Offline Field Use verification on a disposable macOS runner.
#
#   run.sh start      build the calibration programs, start the observers
#   run.sh calibrate  synthetic attempts from bfrcal-ctl and a named child
#   run.sh scenarios  the packaged app: offline startup and idle, missing and
#                     cached models, export, a download cancelled by the
#                     switch to Offline Field Use (left running)
#   run.sh outage     the network interface down and up while that app runs
#   run.sh stop       stop the observers
#
# Observers (raw output stays on the runner, in $RUNNER_TEMP/offline-raw; the
# analysis keeps only what concerns the test's own processes):
#   tcpdump on pktap with per-packet process metadata (-k), every interface;
#   mDNSResponder's unified log (DNS and Bonjour requests name their client);
#   a process table every second (the app's helpers are its descendants).
# Every step writes what it did and when (timeline.tsv, plus a marker
# datagram from a process named bfrcal-mark, so the capture carries the same
# boundaries). A failing step is recorded and the run goes on.
set -u
H="$(cd "$(dirname "$0")" && pwd)"
EVID="${EVIDENCE:?}"
RAW="$RUNNER_TEMP/offline-raw"
CAL="$RUNNER_TEMP/bfrcal"
PROFILES="$RUNNER_TEMP/profiles"
EXE="${APP:?}/Contents/MacOS/BabelFishR"
STATE="$EVID/state.env"
mkdir -p "$EVID" "$RAW" "$CAL" "$PROFILES"

now() { perl -MTime::HiRes=time -e 'printf "%.6f\n", time'; }
say() { printf '%s %s\n' "$(now)" "$*" | tee -a "$EVID/run-log.txt"; }
mark() {   # one line per mark: run 11 put a newline in a label, which broke the timeline
  local label
  label="$(printf '%s' "$1" | tr '\n\t' '; ')"
  printf '%s\t%s\n' "$(now)" "$label" >> "$EVID/timeline.tsv"
  "$CAL/bfrcal-mark" udp 192.0.2.1 9 "MARK $label" >/dev/null 2>&1 || true
  say "MARK $label"
}
remember() { echo "$1=$2" >> "$STATE"; }

# --- the packaged app ----------------------------------------------------------
profile() {   # profile NAME MODE: a disposable profile, setup marked complete
  export BABELFISHR_HOME="$PROFILES/$1"
  mkdir -p "$BABELFISHR_HOME"
  app_cli "profile-$1" mode --set "$2"
  sed -i '' '/^\[setup\]/,/^\[/ s/^completed = false/completed = true/' \
    "$BABELFISHR_HOME/settings.toml"
  grep -nE '^mode =|^completed =' "$BABELFISHR_HOME/settings.toml" \
    >> "$EVID/cli-profile-$1.txt" 2>&1
}

app_cli() {   # app_cli LABEL ARGS...: the packaged executable, recorded
  local label="$1"; shift
  mark "cli-start $label"
  ( cd "$PROFILES" && exec "$EXE" "$@" ) > "$EVID/cli-$label.txt" 2>&1 &
  local pid=$!
  echo "$pid cli-$label $BABELFISHR_HOME" >> "$EVID/app-pids.txt"
  wait "$pid"
  local rc=$?
  echo "exit status $rc" >> "$EVID/cli-$label.txt"
  mark "cli-end $label rc=$rc"
  return $rc
}

gui_start() {   # gui_start LABEL: the packaged app's window, in the background
  ( cd "$PROFILES" && exec "$EXE" ) > "$EVID/gui-$1.txt" 2>&1 &
  GUI_PID=$!
  echo "$GUI_PID gui-$1 $BABELFISHR_HOME" >> "$EVID/app-pids.txt"
  remember GUI_PID "$GUI_PID"
  remember GUI_PROFILE "$BABELFISHR_HOME"
  mark "gui-start $1 pid=$GUI_PID"
}

show() {   # print the synthetic evidence files into the job log (bounded)
  for f in "$EVID"/installer.txt "$EVID"/environment.txt "$EVID"/calibration-*.txt \
           "$EVID"/cached-models.txt "$EVID"/cli-*.txt "$EVID"/outage-*.txt \
           "$EVID"/exports-listing.txt "$EVID"/screen-*.txt "$EVID"/s5-transfer.txt \
           "$EVID"/selftest-map.txt; do
    [ -f "$f" ] || continue
    echo "::group::$(basename "$f")"
    tail -n 120 "$f" | cut -c1-300
    echo "::endgroup::"
  done
  for f in "$EVID"/ui-*.txt; do
    echo "::group::$(basename "$f")"
    grep -iE 'windows:|pressing|pressed|error|exit status|AX|\||Install |OFFLINE FIELD USE|Download|Downloading|cancel|scrolled|posted|^[0-9]+ [0-9]+$' "$f" \
      | head -n 40 | cut -c1-300
    echo "::endgroup::"
  done
  echo "::group::packets-of-interest (calibration windows and the app)"
  head -n 120 "$EVID/packets-of-interest.txt" | cut -c1-260
  echo "::endgroup::"
}

gui_stop() {
  [ -n "${GUI_PID:-}" ] || return 0
  kill -TERM "$GUI_PID" 2>/dev/null
  for _ in $(seq 1 20); do kill -0 "$GUI_PID" 2>/dev/null || break; sleep 1; done
  kill -KILL "$GUI_PID" 2>/dev/null
  mark "gui-stop pid=$GUI_PID"
  GUI_PID=""
}

ui() {   # ui LABEL SECONDS COMMAND ARGS...: accessibility, with a time limit
  local label="$1" limit="$2"; shift 2
  osascript -l JavaScript "$H/ui.js" "$GUI_PID" "$@" > "$EVID/ui-$label.txt" 2>&1 &
  local pid=$!
  ( sleep "$limit"; kill "$pid" 2>/dev/null ) &
  local guard=$!
  wait "$pid"; local rc=$?
  kill "$guard" 2>/dev/null; wait "$guard" 2>/dev/null
  echo "exit status $rc" >> "$EVID/ui-$label.txt"
  say "ui $label: rc=$rc $(head -c 300 "$EVID/ui-$label.txt" | tr '\n' ' ')"
  return $rc
}

ui_async() {   # ui_async LABEL COMMAND ARGS...: a press that may open a menu/dialog
  local label="$1"; shift
  osascript -l JavaScript "$H/ui.js" "$GUI_PID" "$@" > "$EVID/ui-$label.txt" 2>&1 &
  local pid=$!
  ( sleep 120; kill "$pid" 2>/dev/null ) &
  say "ui $label started (pid $pid)"
}

where() {   # where LABEL PATTERN: "X Y", the centre of the element, or nothing
  ui "$1" 60 where "$2" > /dev/null
  grep -E '^[0-9]+ [0-9]+$' "$EVID/ui-$1.txt" | tail -1
}

window_count() {   # window_count LABEL: how many windows BabelFishR has now
  ui "$1" 20 windows > /dev/null
  grep -c ' | ' "$EVID/ui-$1.txt" || true
}

choose_from_menu() {   # LABEL "X Y" PATTERN POSITION CHECK MARK
  # Open a Qt pop-up menu and choose its POSITION-th entry with the keyboard
  # (the pop-up's entries are not exposed to accessibility). Opening is tried
  # by a real mouse click (a CoreGraphics event posted from osascript), then
  # accessibility's AXShowMenu. Keys are sent only once a pop-up window has
  # appeared; the shell function CHECK then says whether the choice took
  # effect. Escape closes whatever is left open before the next try.
  local label="$1" x="${2% *}" y="${2#* }" pattern="$3" position="$4" check="$5"
  local marked="$6" method before after
  for method in cgevent axshowmenu cgevent-again; do
    before="$(window_count "$label-$method-windows-before")"
    case "$method" in
      cgevent*) ui "$label-$method" 20 cgclick "$x" "$y" ;;
      axshowmenu) ui_async "$label-$method" press "$pattern" 20 AXShowMenu,AXPress ;;
    esac
    sleep 2
    after="$(window_count "$label-$method-windows-after")"
    say "menu $label by $method: windows $before -> $after"
    if [ "${after:-0}" -gt "${before:-0}" ]; then
      ui "$label-$method-keys" 20 keys "$position"
      mark "$marked via $method"
      if "$check"; then
        say "menu $label: the choice took effect after opening it by $method"
        return 0
      fi
      ui "$label-$method-escape" 10 escape
    fi
    sleep 1
  done
  return 1
}

geom() {   # geom LABEL: BabelFishR's windows, "title|subrole|x|y|w|h"
  ui "$1" 20 geom > /dev/null
  grep '|' "$EVID/ui-$1.txt"
}

popup_of() {   # popup_of LINES ITEMS: the menu pop-up among geom's windows
  # Qt's pop-up menu has no title, and macOS may report it as an AXDialog
  # (run 11: "|AXDialog|10|551|335|152" under the install button); titled
  # windows are the main window and real dialogs. It must be tall enough to
  # hold ITEMS rows.
  echo "$1" | awk -F'|' -v n="$2" '$2 != "AXStandardWindow" && $6 >= n * 15 &&
    ($1 == "" || ($2 != "AXDialog" && $2 != "AXSystemDialog"))' | head -1
}

choose_by_pointer() {   # LABEL "X Y" ITEMS INDEX MARK
  # Click the menu button (a real mouse event), find the pop-up's window and
  # click its INDEX-th of ITEMS equal rows. If a dialog is already up (an
  # entry was triggered as the menu opened), the choice is made.
  local label="$1" x="${2% *}" y="${2#* }" items="$3" index="$4" marked="$5" lines popup at
  ui "$label-click" 20 cgclick "$x" "$y"
  sleep 1.5
  lines="$(geom "$label-geom")"
  popup="$(popup_of "$lines" "$items")"
  if [ -z "$popup" ]; then
    echo "$lines" | grep -qE '\|AX(System)?Dialog\|' && { mark "$marked (a dialog opened with the menu)"; return 0; }
    say "menu $label: no pop-up window ($lines)"
    return 1
  fi
  at="$(echo "$popup" | awk -F'|' -v n="$items" -v i="$index" \
        '{ pad = 5; h = ($6 - 2 * pad) / n; printf "%d %d", $3 + $5 / 2, $4 + pad + h * (i - 0.5) }')"
  say "menu $label: pop-up $popup; entry $index of $items at $at"
  ui "$label-item" 20 cgclick "${at% *}" "${at#* }"
  mark "$marked via pointer at $at"
  return 0
}

actionable() {   # actionable LABEL "X Y" PATTERN: is that control what a click there reaches?
  # The hit test (what macOS reports under the point) decides when it can be
  # read; otherwise (run 10 read "[object Ref]") the control must at least sit
  # above the bottom bar's Open recording button, which the run-9 clicks hit.
  if ui "$1" 20 hit "${2% *}" "${2#* }" > /dev/null \
      && grep -qE '^AX[A-Za-z]+ \|' "$EVID/ui-$1.txt"; then
    grep -qiE "${3#^}" "$EVID/ui-$1.txt"
    return
  fi
  echo "hit test unreadable: geometric check against the bottom bar at ${OPEN_AT:-?}" >> "$EVID/ui-$1.txt"
  [ -n "${OPEN_AT:-}" ] && [ "${2#* }" -lt $(( ${OPEN_AT#* } - 25 )) ]
}

make_actionable() {   # LABEL PATTERN SCROLL_AT: scroll the sidebar until a click reaches it
  local label="$1" pattern="$2" at="$3" i lines=-10 now before=""
  for i in $(seq 1 8); do
    now="$(where "$label-where-$i" "$pattern")"
    [ -n "$now" ] || return 1
    if actionable "$label-hit-$i" "$now" "$pattern"; then
      say "$label: actionable at $now after $((i - 1)) scroll step(s)"
      echo "$now"
      return 0
    fi
    # Scroll the sidebar; if the control moves the wrong way, reverse.
    if [ -n "$before" ] && [ "${now#* }" -gt "${before#* }" ]; then lines=$((-lines)); fi
    before="$now"
    ui "$label-scroll-$i" 20 scroll "${at% *}" "${at#* }" "$lines" > /dev/null
    sleep 1
  done
  return 1
}

app_bytes() {   # packets and bytes attributed to BabelFishR processes so far
  grep -E "proc BabelFishR:[0-9]+" "$RAW/packets.txt" 2>/dev/null \
    | awk '{ n++; if (match($0, /length [0-9]+/)) b += substr($0, RSTART + 7, RLENGTH - 7) } END { printf "%d packets, %d bytes\n", n, b }'
}

s5_install() {   # Online / Setup: Large v3, a real transfer under way (0: under way)
  local at sidebar lines popup item
  OPEN_AT="$(where s5-where-open '^Open recording')"
  sidebar="$(where s5-where-sidebar '^Install a (Whisper )?speech model')"
  [ -n "$sidebar" ] || { mark "S5-setup-failed (install control not found)"; return 1; }
  # Scroll with the pointer over the sidebar, above the bottom bar.
  at="$(make_actionable s5-install '^Install a (Whisper )?speech model' "${sidebar% *} 300")" || {
    mark "S5-setup-failed (install control never visibly actionable)"; return 1; }
  at="$(echo "$at" | tail -1)"
  shot s5-install-visible
  ui s5-install-click 20 cgclick "${at% *}" "${at#* }"
  sleep 1.5
  lines="$(geom s5-install-geom)"
  if echo "$lines" | grep -q 'Replay a WAV recording'; then
    mark "S5-setup-failed (Replay a WAV recording opened)"
    ui s5-replay-escape 10 escape
    return 1
  fi
  popup="$(popup_of "$lines" 6)"
  [ -n "$popup" ] || { mark "S5-setup-failed (no menu opened: $lines)"; return 1; }
  say "install menu: pop-up $popup"
  # Large v3, the 5th of 6 rows (tiny, base, small, medium, large-v3, large-v3-turbo).
  item="$(echo "$popup" | awk -F'|' '{ pad = 5; h = ($6 - 2 * pad) / 6; printf "%d %d", $3 + $5 / 2, $4 + pad + h * 4.5 }')"
  # Click only if the hit test, when it names a model, names Large v3.
  ui s5-install-item-hit 20 hit "${item% *}" "${item#* }"
  if grep -qE '(Install|Repair|Verify) [A-Z]' "$EVID/ui-s5-install-item-hit.txt" \
      && ! grep -qE 'Large v3 \(' "$EVID/ui-s5-install-item-hit.txt"; then
    mark "S5-setup-failed (row at $item is not Large v3: $(grep -m1 -E '(Install|Repair|Verify) [A-Z]' "$EVID/ui-s5-install-item-hit.txt"))"
    ui s5-install-escape 10 escape
    return 1
  fi
  ui s5-install-item 20 cgclick "${item% *}" "${item#* }"
  mark "S5-install-chosen (Large v3, pointer)"
  sleep 2
  geom s5-confirmation-geom > /dev/null
  shot s5-confirmation
  ui_async s5-confirm press-in 'AXDialog|^Install ' '^Download$' AXPress
  if ! wait_app_traffic "$GUI_PID" 60; then
    ui_async s5-confirm-wide press '^Download$' 60 AXPress
    wait_app_traffic "$GUI_PID" 90 || { mark "S5-download-NOT-started (no packets from the app)"; return 1; }
  fi
  mark "S5-predownload-active (the app's own packets in the capture)"
  for i in 1 2 3; do
    echo "transfer sample $i: $(app_bytes); profile $(folder_kb "$BABELFISHR_HOME") KB; HF cache $(folder_kb "$HOME/.cache/huggingface") KB" \
      >> "$EVID/s5-transfer.txt"
    sleep 3
  done
  killall -9 osascript "System Events" 2>/dev/null
  return 0
}

s5_switch() {   # while the transfer runs: Offline Field Use from the mode menu
  local at lines popup item
  at="$(make_actionable s5-mode '^Operating mode' "$(where s5-where-mode '^Operating mode')")" || {
    mark "S5-switch-NOT-made (mode control not visibly actionable)"; return 1; }
  at="$(echo "$at" | tail -1)"
  ui s5-mode-click 20 cgclick "${at% *}" "${at#* }"
  sleep 1.5
  lines="$(geom s5-mode-geom)"
  popup="$(popup_of "$lines" 3)"
  [ -n "$popup" ] || { mark "S5-switch-NOT-made (no mode menu: $lines)"; return 1; }
  say "mode menu: pop-up $popup"
  # OFFLINE FIELD USE, the 1st of 3 rows.
  item="$(echo "$popup" | awk -F'|' '{ pad = 5; h = ($6 - 2 * pad) / 3; printf "%d %d", $3 + $5 / 2, $4 + pad + h * 0.5 }')"
  ui s5-mode-item-hit 20 hit "${item% *}" "${item#* }"
  ui s5-mode-item 20 cgclick "${item% *}" "${item#* }"
  mark "S5-switch-offline-clicked (Offline Field Use requested)"
  echo "at the request: $(app_bytes)" >> "$EVID/s5-transfer.txt"
  for _ in $(seq 1 60); do
    saved_mode | grep -q field-offline && break
    sleep 1
  done
  if saved_mode | grep -q field-offline; then
    mark "S5-offline-saved (took effect: saved)"
    echo "when saved: $(app_bytes); settings mtime $(stat -f %m "$BABELFISHR_HOME/settings.toml")" >> "$EVID/s5-transfer.txt"
    return 0
  fi
  mark "S5-offline-NOT-saved within 60 s"
  return 1
}

download_started() {   # press Download in the confirmation; the window's packets say
  # Reading the confirmation's contents through accessibility hangs while it
  # is open (revision 7), but pressing its button works (revision 2): press
  # it in the background and judge by the window's own traffic.
  ui_async s5-confirm press '^Download$' 60 AXPress
  wait_app_traffic "$GUI_PID" 120
}

offline_requested() {   # the switch shows in the saved settings within 45 s
  for _ in $(seq 1 45); do
    saved_mode | grep -q field-offline && return 0
    sleep 1
  done
  return 1
}

shot() {
  screencapture -x "$EVID/screen-$1.png" > "$EVID/screen-$1.txt" 2>&1
  echo "exit status $?" >> "$EVID/screen-$1.txt"
}

folder_kb() { du -sk "$1" 2>/dev/null | awk '{print $1+0}'; }

# Packets attributed to any BabelFishR process (proc or eproc): during S5 the
# window is the only one running, and a helper of it counts as the app.
app_packets() { grep -cE "proc BabelFishR:[0-9]+" "$RAW/packets.txt" 2>/dev/null || true; }

wait_app_traffic() {   # wait_app_traffic PID SECONDS: until 500 more app packets
  local start; start=$(app_packets "$1")
  for _ in $(seq 1 "$2"); do
    sleep 1
    [ "$(app_packets "$1")" -gt $((start + 500)) ] && return 0
  done
  return 1
}

wait_growth() {   # wait_growth FOLDER SECONDS: until 1 MB more is in FOLDER
  local start; start=$(folder_kb "$1"); start=${start:-0}
  for _ in $(seq 1 "$2"); do
    sleep 1
    [ "$(folder_kb "$1")" -gt $((start + 1024)) ] && return 0
  done
  return 1
}

saved_mode() { grep -m1 -E '^mode = ' "$BABELFISHR_HOME/settings.toml" 2>/dev/null; }

# --- phases --------------------------------------------------------------------
start() {
  : > "$STATE"
  clang -O2 -Wall -o "$CAL/bfrcal-ctl" "$H/bfrcal.c"
  cp "$CAL/bfrcal-ctl" "$CAL/bfrcal-child"
  cp "$CAL/bfrcal-ctl" "$CAL/bfrcal-mark"
  local iface
  iface="$(route -n get default 2>/dev/null | awk '/interface:/{print $2}')"
  remember IFACE "$iface"
  {
    sw_vers; uname -a; sysctl -n machdep.cpu.brand_string hw.model 2>/dev/null
    echo "runner: ${RUNNER_NAME:-} ${ImageOS:-} ${ImageVersion:-}"
    echo "default route interface: $iface"; ifconfig "$iface" | grep -E 'inet |status'
    tcpdump --version 2>&1 | head -2
    echo "observer: tcpdump -n -tt -l -i pktap,all -k; log stream (mDNSResponder); ps -axo every 1 s"
  } > "$EVID/environment.txt" 2>&1
  sudo -n tcpdump -n -tt -l -i pktap,all -k > "$RAW/packets.txt" 2> "$RAW/tcpdump.err" &
  sleep 3
  if ! pgrep -x tcpdump > /dev/null; then
    echo "pktap,all refused; trying pktap" >> "$EVID/environment.txt"
    sudo -n tcpdump -n -tt -l -i pktap -k > "$RAW/packets.txt" 2>> "$RAW/tcpdump.err" &
    sleep 3
  fi
  head -5 "$RAW/tcpdump.err" | sed 's/^/tcpdump: /' >> "$EVID/environment.txt"
  pgrep -x tcpdump > /dev/null && echo "tcpdump running" >> "$EVID/environment.txt" \
    || echo "TCPDUMP NOT RUNNING" >> "$EVID/environment.txt"
  sudo -n log stream --style syslog --info --debug \
    --predicate 'process == "mDNSResponder"' > "$RAW/mdns.log" 2>&1 &
  ( while :; do t=$(now); ps -axo pid=,ppid=,comm= | sed "s|^|$t |"; sleep 1; done ) \
    > "$RAW/procs.log" 2>&1 &
  remember PS_LOOP "$!"
  sleep 2
  mark "observers-started"
}

calibrate() {
  # shellcheck disable=SC1090
  . "$STATE"
  mark "calibration-start (the runner's network is up)"
  local n=0
  cal() {   # cal WHAT COMMAND...: one synthetic attempt, between two marks
    n=$((n + 1))
    mark "cal-$n-start $1"
    local what="$1"; shift
    "$@" > "$EVID/calibration-$n-$what.txt" 2>&1
    echo "exit status $?" >> "$EVID/calibration-$n-$what.txt"
    sleep 3
    mark "cal-$n-end $what"
  }
  cal dns-resolves "$CAL/bfrcal-ctl" dns example.com
  cal dns-nxdomain "$CAL/bfrcal-ctl" dns "bfrcal-nx-$RANDOM$RANDOM.example.com"
  cal tcp-connects "$CAL/bfrcal-ctl" tcp example.com 80 5000
  cal tcp-unanswered-by-child "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" tcp 192.0.2.1 9 3000
  cal udp-by-child "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" udp 192.0.2.1 9 bfrcal-calibration
  cal dns-by-child "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" dns example.org
  cal tcp6-direct-by-child "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" tcp 2001:db8::1 9 3000
  cal mdns-query "$CAL/bfrcal-ctl" mcast "$(ipconfig getifaddr "$IFACE")"
  cal bonjour-register-by-child "$CAL/bfrcal-ctl" spawn 6 /usr/bin/dns-sd -R bfrcal-calibration _bfrcal._tcp local 9
  mark "calibration-end"
}

scenarios() {
  # S1: Offline startup and idle, the window up, no model in the profile.
  profile offline-missing field-offline
  mark "S1-start offline startup and idle (window, model missing)"
  gui_start s1
  sleep 20
  ui s1-startup 60 dump
  shot s1-startup
  sleep 45
  mark "S1-end"
  gui_stop

  # S2: processing with the model missing, and a model without its tokenizer.
  mark "S2-start processing, model missing (offline)"
  app_cli fixture selftest --workdir "$PROFILES/fixture"
  app_cli replay-missing-model replay "$PROFILES/fixture/selftest.wav" \
    --name "missing model" --source-language en
  app_cli tokenizer-missing --selftest-offline-tokenizer
  mark "S2-end"

  # S3: a pinned model downloaded in Online / Setup (pre-switch), then
  # processing with it in Offline Field Use. S4: export, offline.
  profile cached online-setup
  mark "S3-predownload-start (Online / Setup: the pinned tiny model)"
  app_cli prepare-tiny prepare-field --asr-model tiny
  mark "S3-predownload-end"
  du -sk "$BABELFISHR_HOME/models"/* > "$EVID/cached-models.txt" 2>&1
  # prepare-field returns 1 here (no translation pack), so the setup record
  # does not select the model: select the cached tiny model for processing.
  sed -i '' '/^\[asr\]/,/^\[/ s/^model = .*/model = "tiny"/' "$BABELFISHR_HOME/settings.toml"
  grep -nE '^\[asr\]|^model = ' "$BABELFISHR_HOME/settings.toml" >> "$EVID/cached-models.txt"
  app_cli mode-offline mode --set field-offline
  mark "S3-offline-start processing with the cached model"
  app_cli replay-cached-model replay "$PROFILES/fixture/selftest.wav" \
    --name "cached model" --source-language en
  app_cli field-check field-check
  mark "S4-start export (offline)"
  mkdir -p "$PROFILES/exports"
  app_cli export-bundle export --format bundle --zip --output "$PROFILES/exports/bundle"
  app_cli export-markdown export --format md --output "$PROFILES/exports/transcript.md"
  ls -la "$PROFILES/exports" > "$EVID/exports-listing.txt" 2>&1
  mark "S4-end"

  # S7: the packaged selftest in a fresh work directory and profile, mapped
  # burst by burst to what it recorded.
  export BABELFISHR_HOME="$PROFILES/selftest-home"
  mkdir -p "$BABELFISHR_HOME"
  mark "S7-start packaged selftest, fresh work directory"
  app_cli selftest-fresh selftest --workdir "$PROFILES/selftest-fresh"
  python3 "$H/selftest_map.py" "$PROFILES/selftest-fresh" "$EVID/selftest-map.json" \
    > "$EVID/selftest-map.txt" 2>&1
  mark "S7-end"

  # S5: in the window, a model download in Online / Setup, then Offline Field
  # Use chosen while it runs. The app is left running for the outage.
  profile switching online-setup
  mark "S5-start window in Online / Setup"
  gui_start s5
  sleep 20
  ui s5-before 60 dump
  ui s5-close-assistant 30 press '^Cancel$' 20 AXPress
  sleep 3
  if s5_install && s5_switch; then
    echo "S5_DONE=yes" >> "$STATE"
  else
    echo "S5_DONE=no" >> "$STATE"
  fi
  sleep 10
  geom s5-after-geom > /dev/null
  shot s5-after
  ui s5-mode-after 60 find '^Operating mode'
  echo "models folder after: $(folder_kb "$BABELFISHR_HOME/models") KB" >> "$EVID/run-log.txt"
  sleep 45
  echo "models folder 45 s later: $(folder_kb "$BABELFISHR_HOME/models") KB" >> "$EVID/run-log.txt"
  saved_mode >> "$EVID/run-log.txt"
  mark "S5-end (window left running)"
}

control() {   # control LABEL: the control process tries DNS and a connection
  mark "S6-control-$1-start"
  "$CAL/bfrcal-ctl" dns example.com > "$EVID/outage-$1-dns.txt" 2>&1
  local d=$?
  "$CAL/bfrcal-ctl" tcp example.com 80 3000 > "$EVID/outage-$1-tcp.txt" 2>&1
  local t=$?
  "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" tcp 192.0.2.1 9 2000 \
    > "$EVID/outage-$1-direct.txt" 2>&1
  sleep 2
  mark "S6-control-$1-end"
  say "control $1: dns rc=$d tcp rc=$t"
  [ $d -eq 0 ] && [ $t -eq 0 ]
}

outage() {
  # shellcheck disable=SC1090
  . "$STATE"
  export BABELFISHR_HOME="$GUI_PROFILE"
  if [ "${S5_DONE:-no}" = yes ] && kill -0 "$GUI_PID" 2>/dev/null \
      && saved_mode | grep -q field-offline; then
    mark "S6-start network loss and return: the S5 app and profile, in Offline Field Use"
  else
    say "PRECONDITION MISSING: the S5 app did not reach Offline Field Use after a download"
    gui_stop
    export BABELFISHR_HOME="$PROFILES/offline-missing"
    gui_start s6
    sleep 20
    mark "S6-start network loss and return: PRECONDITION MISSING, a fresh Offline window (not the S5 app)"
  fi
  control before
  mark "S6-network-down $IFACE"
  sudo -n ifconfig "$IFACE" down
  sleep 3
  ifconfig "$IFACE" | grep -E 'flags|inet ' > "$EVID/outage-interface-down.txt" 2>&1
  control during-1 && say "UNEXPECTED: the control reached the network while it was down"
  sleep 25
  control during-2
  mark "S6-network-up $IFACE"
  sudo -n ifconfig "$IFACE" up
  sudo -n ipconfig set "$IFACE" DHCP
  for i in $(seq 1 30); do
    sleep 3
    control "after-$i" && break
  done
  ifconfig "$IFACE" | grep -E 'flags|inet ' > "$EVID/outage-interface-up.txt" 2>&1
  mark "S6-network-restored"
  sleep 75
  ui s6-after 60 dump
  mark "S6-end"
  gui_stop
}

stop() {
  # shellcheck disable=SC1090
  . "$STATE" 2>/dev/null
  mark "observers-stopping"
  sleep 2
  sudo -n pkill -INT -x tcpdump
  sudo -n pkill -f 'log stream --style syslog'
  [ -n "${PS_LOOP:-}" ] && kill "$PS_LOOP" 2>/dev/null
  sleep 2
  cp "$RAW/tcpdump.err" "$EVID/tcpdump-stderr.txt" 2>/dev/null
  # The app's own logs from the disposable profiles (synthetic data only).
  for log in "$PROFILES"/*/Logs/babelfishr.log; do
    [ -f "$log" ] && cp "$log" "$EVID/app-log-$(basename "$(dirname "$(dirname "$log")")").txt"
  done
  return 0
}

"$@"
