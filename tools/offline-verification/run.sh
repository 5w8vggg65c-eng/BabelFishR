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
#   tcpdump on pktap with per-packet process metadata (-k), every interface,
#   and its own drop counters on request (SIGINFO, see loss());
#   mDNSResponder's unified log (DNS and Bonjour requests name their client);
#   a process table every second (the app's helpers are its descendants).
# Every step writes what it did and when (timeline.tsv, plus a marker
# datagram from a process named bfrcal-mark, so the capture carries the same
# boundaries). A failing step is recorded and the run goes on. Marks starting
# "ctl-" bracket the harness's own control actions and do not start a phase.
#
# S5's transfer is paced (dummynet, inbound TCP from port 443 only, S5 only)
# so the Large v3 download is still running when Offline Field Use is chosen;
# sampler.py records the model bytes on disk and the app's packets twice a
# second throughout.
set -u
H="$(cd "$(dirname "$0")" && pwd)"
EVID="${EVIDENCE:?}"
RAW="$RUNNER_TEMP/offline-raw"
CAL="$RUNNER_TEMP/bfrcal"
PROFILES="$RUNNER_TEMP/profiles"
EXE="${APP:?}/Contents/MacOS/BabelFishR"
STATE="$EVID/state.env"
mkdir -p "$EVID" "$RAW" "$CAL" "$PROFILES"

# S5's pace: about 5 MB/s, so the 3.1 GB model needs about 10 minutes while
# the switch comes well inside the first minute. The pacing control fetches
# 16 MB of that same pinned file (model_pins.py) with curl, unpaced and paced.
PACE_RATE="40Mbit/s"
PACE_MAX_BPS=8000000
PACE_URL="https://huggingface.co/Systran/faster-whisper-large-v3/resolve/edaa852ec7e145841d8ffdb056a99866b5f0a478/model.bin"
PACE_ANCHOR="com.apple/bfr-pace"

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

loss() {   # loss LABEL: the capture's own counters now, for per-window loss
  # tcpdump prints "N packets captured, M received by filter, K dropped by
  # kernel" on SIGINFO. Both writers append to the same file, so each
  # request line is followed by its answer.
  printf 'STATS-REQUEST %s %s\n' "$(now)" "$1" >> "$RAW/tcpdump.err"
  sudo -n pkill -INFO -x tcpdump
  sleep 0.3
}

# --- pacing (S5 only) ------------------------------------------------------------
pace_probe() {   # pace_probe LABEL: the control's 16 MB fetch from the model's host
  mark "ctl-pace-$1-start"
  curl -sS -L -r 0-16777215 -o /dev/null --max-time 60 \
    -w 'http %{http_code} bytes %{size_download} seconds %{time_total} rate %{speed_download}\n' \
    "$PACE_URL" > "$EVID/pace-$1.txt" 2>&1
  echo "exit status $?" >> "$EVID/pace-$1.txt"
  mark "ctl-pace-$1-end"
}

pace_rate() {   # pace_rate LABEL: that fetch's rate in bytes per second, or nothing
  awk '/^http /{ printf "%d\n", $8 }' "$EVID/pace-$1.txt" 2>/dev/null | tail -1
}

pace_rules() {   # (re)load the anchor's one rule and show what pf holds
  echo "dummynet in quick proto tcp from any port 443 to any pipe 1" \
    | sudo -n pfctl -a "$PACE_ANCHOR" -f - 2>&1
  sudo -n pfctl -a "$PACE_ANCHOR" -s dummynet 2>&1
}

pace_on() {   # pace S5's inbound HTTPS; 0 when the control's fetch shows it paced
  local rate token
  {
    echo "== dnctl pipe"
    sudo -n dnctl pipe 1 config bw "$PACE_RATE" queue 100 2>&1 \
      || sudo -n dnctl pipe 1 config bw "$PACE_RATE" 2>&1
    sudo -n dnctl list 2>&1
    echo "== method 1: anchor $PACE_ANCHOR under the loaded ruleset"
    pace_rules
    sudo -n pfctl -E 2>&1
  } >> "$EVID/pace.txt" 2>&1
  token="$(awk '/Token/{ print $NF }' "$EVID/pace.txt" | tail -1)"
  remember PF_TOKEN "$token"
  remember PACED yes
  pace_probe paced-1
  rate="$(pace_rate paced-1)"
  echo "paced fetch (method 1): ${rate:-?} B/s" >> "$EVID/pace.txt"
  if [ -n "$rate" ] && [ "$rate" -gt 0 ] && [ "$rate" -lt "$PACE_MAX_BPS" ]; then return 0; fi
  {
    echo "== method 2: /etc/pf.conf reloaded (its dummynet-anchor \"com.apple/*\"), then the anchor"
    grep -nE 'anchor' /etc/pf.conf
    sudo -n pfctl -f /etc/pf.conf 2>&1
    pace_rules
    sudo -n pfctl -s info 2>&1 | head -3
  } >> "$EVID/pace.txt" 2>&1
  pace_probe paced-2
  rate="$(pace_rate paced-2)"
  echo "paced fetch (method 2): ${rate:-?} B/s" >> "$EVID/pace.txt"
  [ -n "$rate" ] && [ "$rate" -gt 0 ] && [ "$rate" -lt "$PACE_MAX_BPS" ]
}

pace_off() {   # remove S5's pacing (safe to repeat)
  # shellcheck disable=SC1090
  . "$STATE" 2>/dev/null
  [ "${PACED:-}" = yes ] || return 0
  {
    echo "== pacing off"
    sudo -n pfctl -a "$PACE_ANCHOR" -F all 2>&1
    [ -n "${PF_TOKEN:-}" ] && sudo -n pfctl -X "$PF_TOKEN" 2>&1
    sudo -n dnctl -q flush 2>&1
  } >> "$EVID/pace.txt" 2>&1
  remember PACED no
  mark "ctl-pacing-off"
}

# --- S5's samples (sampler.py) -----------------------------------------------------
sampled() {   # sampled COLUMN: that column of the newest sample, a number
  local v; v="$(tail -1 "$EVID/s5-samples.tsv" 2>/dev/null | cut -f "$1")"
  v="${v%%.*}"; v="${v//[^0-9]/}"; echo "${v:-0}"
}

wait_app_packets() {   # wait_app_packets N SECONDS: until N more app packets
  local start; start="$(sampled 3)"
  for _ in $(seq 1 "$2"); do
    sleep 1
    [ "$(sampled 3)" -gt $((start + $1)) ] && return 0
  done
  return 1
}

transfer_rising() {   # the model bytes rose at least twice in the last 6 s of samples
  awk -F'\t' -v since="$(($(date +%s) - 6))" \
    'NR > 1 && $1 + 0 >= since { if (seen && $2 + 0 > prev + 0) up++; prev = $2; seen = 1 }
     END { exit !(up >= 2) }' "$EVID/s5-samples.tsv"
}

ctl_probe() {   # ctl_probe LABEL: the control's DNS lookup and TCP connection, now
  mark "ctl-$1-start"
  "$CAL/bfrcal-ctl" dns example.com > "$EVID/control-$1-dns.txt" 2>&1
  echo "exit status $?" >> "$EVID/control-$1-dns.txt"
  "$CAL/bfrcal-ctl" tcp example.com 80 3000 > "$EVID/control-$1-tcp.txt" 2>&1
  echo "exit status $?" >> "$EVID/control-$1-tcp.txt"
  mark "ctl-$1-end"
}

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
           "$EVID"/exports-listing.txt "$EVID"/screen-*.txt "$EVID"/pace.txt "$EVID"/pace-*.txt \
           "$EVID"/control-*.txt "$EVID"/selftest-map.txt "$EVID"/s5-critical.txt \
           "$EVID"/capture-loss.txt "$EVID"/dtrace-selftest.txt "$EVID"/observer-drain.txt \
           "$EVID"/syscall-attempts.txt; do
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
  echo "::group::the app's resolver log lines, classified (dns-classified.tsv)"
  grep -F 'BabelFishR' "$EVID/dns-classified.tsv" 2>/dev/null | cut -c1-300 | head -n 80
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

s5_install() {   # Online / Setup: Large v3, a real transfer under way (0: under way)
  local at sidebar lines popup item
  OPEN_AT="$(where s5-where-open '^Open recording')"
  sidebar="$(where s5-where-sidebar '^Install a (Whisper )?speech model')"
  [ -n "$sidebar" ] || { mark "S5-setup-failed (install control not found)"; return 1; }
  # Scroll with the pointer over the sidebar, above the bottom bar.
  at="$(make_actionable s5-install '^Install a (Whisper )?speech model' "${sidebar% *} 300")" || {
    mark "S5-setup-failed (install control never visibly actionable)"; return 1; }
  at="$(echo "$at" | tail -1)"
  # Find the mode control now, after the sidebar has scrolled and before the
  # download starts, so the switch later is one quick hit test and a click.
  MODE_AT="$(where s5-where-mode '^Operating mode')"
  if [ -n "$MODE_AT" ] && actionable s5-mode-hit-early "$MODE_AT" '^Operating mode'; then
    say "mode control located before the download, at $MODE_AT"
  else
    say "mode control NOT located before the download (${MODE_AT:-not found})"
    MODE_AT=""
  fi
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
  if ! wait_app_packets 500 60; then
    ui_async s5-confirm-wide press '^Download$' 60 AXPress
    wait_app_packets 500 90 || { mark "S5-download-NOT-started (no packets from the app)"; return 1; }
  fi
  mark "S5-predownload-active (the app's own packets in the capture)"
  loss s5-download-active
  # The background press may never return while the dialog was up.
  killall -9 osascript "System Events" 2>/dev/null
  return 0
}

s5_switch() {   # while the transfer runs: Offline Field Use from the mode menu
  local at lines popup item mtime
  # The model bytes on disk must still be rising just before the switch.
  for _ in $(seq 1 30); do transfer_rising && break; sleep 1; done
  if transfer_rising; then
    mark "S5-transfer-rising (model bytes rose at least twice in the last 6 s)"
  else
    mark "S5-transfer-NOT-rising before the switch (model bytes flat for 6 s)"
  fi
  at="$MODE_AT"
  if [ -z "$at" ] || ! actionable s5-mode-hit "$at" '^Operating mode'; then
    at="$(make_actionable s5-mode '^Operating mode' "$(where s5-where-mode '^Operating mode')")" || {
      mark "S5-switch-NOT-made (mode control not visibly actionable)"; return 1; }
    at="$(echo "$at" | tail -1)"
  fi
  loss s5-before-switch
  ctl_probe s5-before-switch
  mark "S5-switch-menu-open (the mode menu requested at $at)"
  ui s5-mode-click 20 cgclick "${at% *}" "${at#* }"
  sleep 1.5
  lines="$(geom s5-mode-geom)"
  popup="$(popup_of "$lines" 3)"
  [ -n "$popup" ] || { mark "S5-switch-NOT-made (no mode menu: $lines)"; return 1; }
  say "mode menu: pop-up $popup"
  # OFFLINE FIELD USE, the 1st of 3 rows; click only if the hit test, when it
  # names a menu item, names that one.
  item="$(echo "$popup" | awk -F'|' '{ pad = 5; h = ($6 - 2 * pad) / 3; printf "%d %d", $3 + $5 / 2, $4 + pad + h * 0.5 }')"
  ui s5-mode-item-hit 20 hit "${item% *}" "${item#* }"
  if grep -q '^AXMenuItem' "$EVID/ui-s5-mode-item-hit.txt" \
      && ! grep -q 'OFFLINE FIELD USE' "$EVID/ui-s5-mode-item-hit.txt"; then
    mark "S5-switch-NOT-made (row at $item is $(grep -m1 '^AXMenuItem' "$EVID/ui-s5-mode-item-hit.txt"))"
    ui s5-mode-escape 10 escape
    return 1
  fi
  ui s5-mode-item 20 cgclick "${item% *}" "${item#* }"
  mark "S5-switch-offline-clicked (Offline Field Use requested)"
  # The app saves the mode only once its transfers have settled (app.py
  # ModeTransition, up to 30 s, else declined): the settings file's write time
  # is when the mode took effect.
  for _ in $(seq 1 225); do
    saved_mode | grep -q field-offline && break
    sleep 0.2
  done
  if saved_mode | grep -q field-offline; then
    mtime="$(stat -f %Fm "$BABELFISHR_HOME/settings.toml")"
    mark "S5-offline-saved (took effect: settings written at $mtime)"
    loss s5-after-saved
    ctl_probe s5-after-saved
    return 0
  fi
  mark "S5-offline-NOT-saved within 45 s (declined, or still settling)"
  ui s5-declined 60 dump
  return 1
}

shot() {
  screencapture -x "$EVID/screen-$1.png" > "$EVID/screen-$1.txt" 2>&1
  echo "exit status $?" >> "$EVID/screen-$1.txt"
}

folder_kb() { du -sk "$1" 2>/dev/null | awk '{print $1+0}'; }

saved_mode() { grep -m1 -E '^mode = ' "$BABELFISHR_HOME/settings.toml" 2>/dev/null; }

# --- phases --------------------------------------------------------------------
start() {
  : > "$STATE"
  clang -O2 -Wall -o "$CAL/bfrcal-ctl" "$H/bfrcal.c"
  local n
  for n in bfrcal-child bfrcal-mark bfrcal-quiet bfrcal-other bfrcal-hard; do
    cp "$CAL/bfrcal-ctl" "$CAL/$n"
  done
  # Signed like the packaged app (ad hoc, hardened runtime).
  codesign -s - -f -o runtime "$CAL/bfrcal-hard" > /dev/null 2>&1
  remember PYBIN "$(python3 -c 'import os, sys; print(os.path.realpath(sys.executable))')"
  local iface
  iface="$(route -n get default 2>/dev/null | awk '/interface:/{print $2}')"
  remember IFACE "$iface"
  {
    sw_vers; uname -a; sysctl -n machdep.cpu.brand_string hw.model 2>/dev/null
    echo "runner: ${RUNNER_NAME:-} ${ImageOS:-} ${ImageVersion:-}"
    echo "== csrutil status (as found; not changed)"; csrutil status 2>&1
    echo "default route interface: $iface"; ifconfig "$iface" | grep -E 'inet |status'
    tcpdump --version 2>&1 | head -2
    echo "observer: tcpdump -n -tt -l -i pktap,all -k -B 16384; log stream (mDNSResponder); ps -axo every 1 s; dtrace (observer-calibration/observe.d)"
    # Run 12 lost 871,951 packets in the kernel: a larger capture buffer.
    echo "bpf buffer limit: $(sudo -n sysctl -w debug.bpf_maxbufsize=16777216 2>&1)"
    echo "timezone: $(date +%z)"
    echo "== control signing"; codesign -dv "$CAL/bfrcal-hard" 2>&1 | grep -E '^CodeDirectory'
  } > "$EVID/environment.txt" 2>&1
  # The calibrated syscall observer (observer-calibration run 2): every
  # process's Internet-family connect/sendto/sendmsg with pid, parent,
  # destination and errno, including attempts that fail before a packet.
  {
    echo "== compile observe.d"; sudo -n dtrace -Z -e -s "$H/../observer-calibration/observe.d"; echo "exit $?"
  } > "$EVID/dtrace-selftest.txt" 2>&1
  sudo -n dtrace -Z -q -s "$H/../observer-calibration/observe.d" -o "$RAW/dtrace.out" 2>> "$RAW/dtrace.err" &
  # stderr is appended to (not truncated) so loss() can interleave its requests.
  sudo -n tcpdump -n -tt -l -i pktap,all -k -B 16384 > "$RAW/packets.txt" 2>> "$RAW/tcpdump.err" &
  sleep 3
  if ! pgrep -x tcpdump > /dev/null; then
    echo "-B 16384 refused; trying without it" >> "$EVID/environment.txt"
    sudo -n tcpdump -n -tt -l -i pktap,all -k > "$RAW/packets.txt" 2>> "$RAW/tcpdump.err" &
    sleep 3
  fi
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
  local i
  for i in $(seq 1 30); do
    grep -q '^READY' "$RAW/dtrace.out" 2>/dev/null && break
    sleep 1
  done
  if grep -q '^READY' "$RAW/dtrace.out" 2>/dev/null; then
    echo "dtrace observer: running (READY after ${i} s)" >> "$EVID/environment.txt"
  else
    { echo "dtrace observer: NOT RUNNING"; head -20 "$RAW/dtrace.err" | sed 's/^/  dtrace: /'; } \
      >> "$EVID/environment.txt"
  fi
  sleep 2
  mark "observers-started"
  loss observers-started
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
  # The observer-calibration controls, folded in (unique ports name the attempt).
  cal silent-child "$CAL/bfrcal-ctl" spawn 5 "$CAL/bfrcal-quiet"
  cal tcp6-direct-by-hardened-child "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-hard" tcp 2001:db8::1 40006 3000
  cal tcp6-direct-by-python-child "$CAL/bfrcal-ctl" spawn 10 "$PYBIN" -c "import os, socket, sys
s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM); s.settimeout(3)
try:
    s.connect(('2001:db8::1', 40008)); print(f'python[{os.getpid()}] tcp 2001:db8::1:40008 -> connected')
except OSError as e:
    print(f'python[{os.getpid()}] tcp 2001:db8::1:40008 -> not connected: {e.strerror} (errno {e.errno})'); sys.exit(1)"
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

  # S5: in the window, a model download in Online / Setup, paced so it is
  # still running when Offline Field Use is chosen. The app is left running
  # for the outage; the sampler keeps sampling until the observers stop.
  profile switching online-setup
  mark "S5-start window in Online / Setup"
  pace_probe unpaced
  if pace_on; then
    say "pacing on: control fetch $(pace_rate unpaced) B/s unpaced; paced $(pace_rate paced-1) (method 1) $(pace_rate paced-2) (method 2) B/s"
  else
    say "PACING NOT EFFECTIVE: the control's fetch was not slowed (see pace.txt)"
    mark "ctl-pacing-not-effective"
  fi
  python3 "$H/sampler.py" "$RAW/packets.txt" "$BABELFISHR_HOME/models" "$EVID/s5-samples.tsv" 0.5 \
    > "$EVID/sampler-stderr.txt" 2>&1 &
  remember SAMPLER "$!"
  gui_start s5
  sleep 20
  ui s5-before 60 dump
  ui s5-close-assistant 30 press '^Cancel$' 20 AXPress
  sleep 3
  MODE_AT=""
  if s5_install && s5_switch; then
    echo "S5_DONE=yes" >> "$STATE"
  else
    echo "S5_DONE=no" >> "$STATE"
  fi
  sleep 5
  geom s5-after-geom > /dev/null
  shot s5-after
  ui s5-mode-after 60 find '^Operating mode'
  ui s5-after-dump 60 dump
  echo "models folder after: $(folder_kb "$BABELFISHR_HOME/models") KB" >> "$EVID/run-log.txt"
  sleep 45
  echo "models folder 45 s later: $(folder_kb "$BABELFISHR_HOME/models") KB" >> "$EVID/run-log.txt"
  saved_mode >> "$EVID/run-log.txt"
  mark "S5-end (window left running)"
  loss s5-end
  pace_off
}

control() {   # control LABEL: the control process tries DNS and a connection
  mark "S6-control-$1-start"
  "$CAL/bfrcal-ctl" dns example.com > "$EVID/outage-$1-dns.txt" 2>&1
  local d=$?
  "$CAL/bfrcal-ctl" tcp example.com 80 3000 > "$EVID/outage-$1-tcp.txt" 2>&1
  local t=$?
  # An unrelated origin (not a child of the control) tries at the same time,
  # on its own port, so the observer must keep the two apart.
  "$CAL/bfrcal-other" tcp 192.0.2.1 40005 2000 > "$EVID/outage-$1-unrelated.txt" 2>&1 &
  local other=$!
  "$CAL/bfrcal-ctl" spawn 10 "$CAL/bfrcal-child" tcp 192.0.2.1 9 2000 \
    > "$EVID/outage-$1-direct.txt" 2>&1
  wait "$other"
  sleep 2
  mark "S6-control-$1-end"
  say "control $1: dns rc=$d tcp rc=$t"
  [ $d -eq 0 ] && [ $t -eq 0 ]
}

outage() {
  # shellcheck disable=SC1090
  . "$STATE"
  pace_off
  export BABELFISHR_HOME="$GUI_PROFILE"
  loss s6-start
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
  loss s6-network-restored
  sleep 75
  ui s6-after 60 dump
  loss s6-end
  mark "S6-end"
  gui_stop
}

stop() {
  # shellcheck disable=SC1090
  . "$STATE" 2>/dev/null
  pace_off
  mark "observers-stopping"
  loss observers-stopping
  sleep 2
  # SIGTERM for DTrace: started in the background of a non-interactive
  # script it keeps SIGINT ignored (observer calibration run 2).
  sudo -n pkill -TERM -x dtrace
  sudo -n pkill -INT -x tcpdump
  sudo -n pkill -f 'log stream --style syslog'
  [ -n "${PS_LOOP:-}" ] && kill "$PS_LOOP" 2>/dev/null
  [ -n "${SAMPLER:-}" ] && kill "$SAMPLER" 2>/dev/null
  # Drain: copy only once each observer has exited and flushed; a copy made
  # while one still runs is PARTIAL, and observer-drain.txt says so.
  local name i
  : > "$EVID/observer-drain.txt"
  for name in dtrace tcpdump; do
    for i in $(seq 1 60); do pgrep -x "$name" > /dev/null || break; sleep 0.5; done
    if pgrep -x "$name" > /dev/null; then
      echo "$name: STILL RUNNING after 30 s - its copy is PARTIAL" >> "$EVID/observer-drain.txt"
    else
      echo "$name: exited (drained)" >> "$EVID/observer-drain.txt"
    fi
  done
  cp "$RAW/dtrace.out" "$EVID/dtrace.out" 2>/dev/null
  cp "$RAW/dtrace.err" "$EVID/dtrace-stderr.txt" 2>/dev/null
  echo "copied dtrace.out: $(grep -c . "$EVID/dtrace.out" 2>/dev/null) lines, sha256 $(shasum -a 256 "$EVID/dtrace.out" 2>/dev/null | awk '{print $1}')" \
    >> "$EVID/observer-drain.txt"
  cp "$RAW/tcpdump.err" "$EVID/tcpdump-stderr.txt" 2>/dev/null
  # The resolver log as captured, every line (the analysis keeps and
  # classifies only the lines naming the test's processes).
  cp "$RAW/mdns.log" "$EVID/resolver-raw.log" 2>/dev/null
  # The app's own logs from the disposable profiles (synthetic data only).
  for log in "$PROFILES"/*/Logs/babelfishr.log; do
    [ -f "$log" ] && cp "$log" "$EVID/app-log-$(basename "$(dirname "$(dirname "$log")")").txt"
  done
  return 0
}

"$@"
