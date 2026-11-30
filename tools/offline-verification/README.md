# Packaged Offline Field Use verification

Run by `.github/workflows/macos-offline-verification.yml` on a fresh
GitHub-hosted Apple Silicon runner, when the tip commit says
`[verify macOS offline]`. It produces evidence about an installer that already
exists; it builds, signs and publishes nothing, and changes no application
code.

1. `fetch_installer.sh` downloads the installer artifact by ID, checks that it
   belongs to the expected build run and commit, verifies the DMG's SHA-256,
   and mounts the DMG read-only. Every app step runs the executable inside it.
2. `run.sh start` starts the observers: `tcpdump` on `pktap` with per-packet
   process metadata (`-k`) on every interface, mDNSResponder's unified log
   (DNS and Bonjour requests name their client process), and a process table
   every second (the app's helpers are its descendants).
3. `run.sh calibrate` makes harmless synthetic attempts from a control process
   (`bfrcal-ctl`, built from `bfrcal.c`) and a named child (`bfrcal-child`,
   and `dns-sd`): DNS that resolves and DNS that fails, a TCP connection that
   opens and one that is never answered, a UDP datagram, an mDNS query and a
   Bonjour registration. The analysis records, for each, which process the
   observer attributed it to, or that it could not.
4. `run.sh scenarios`, each with its own disposable profile: Offline startup
   and idle with the window up; processing with the model missing and with a
   model lacking its tokenizer; a pinned model downloaded in Online / Setup
   and then used offline; export; and in the window, a model download in
   Online / Setup with Offline Field Use chosen while it runs (driven through
   macOS accessibility - `ui.js`).
   That download is paced (dummynet: inbound TCP from port 443, about 5 MB/s,
   during S5 only) so it is still running at the click; a control `curl`
   fetch of the same file, unpaced and paced, shows whether the pacing took.
   `sampler.py` records the model bytes in the profile and the app's packets
   twice a second; the mode control is located before the download starts;
   the control's DNS and TCP attempts bracket the switch; tcpdump's own
   counters (SIGINFO) give the capture's loss per window.
5. `run.sh outage` takes the runner's network interface down and up while that
   app keeps running, with the control showing the loss and the return.

Each step is bracketed by marks in `timeline.tsv` and by a marker datagram
from `bfrcal-mark`, so the capture carries the same boundaries; `ctl-` marks
bracket the harness's own actions without starting a phase. `analyze.py`
keeps only the lines that concern the test's own processes; other processes
on the runner appear as packet counts by name. Resolver lines are classified
(`dns-classified.tsv`): only a new query or registration counts as a
request; the opening or teardown of a resolver connection is reported apart,
and an operation it does not know is listed for review. The raw resolver log
is kept (`resolver-raw.log`); the raw capture stays on the runner.

The calibrated syscall observer (`../observer-calibration/observe.d`, DTrace)
runs for the whole job: every Internet-family `connect`, `connectx`,
`sendto` and `sendmsg` with pid, parent, full destination port and the
matched return, so an attempt by the app or a helper that fails before any
packet (no route, interface down) is attributed. The calibration controls
of that harness are folded in (silent child, hardened-runtime and Python
children, an unrelated origin beside each outage control). DTrace is stopped
with SIGTERM and drained before its trace is copied; the analysis requires
the archived trace to equal the analysed one byte for byte, reports SIP as
found, and draws S5's boundary at the settings write, counting a packet
after it as a teardown only on a flow opened before it.
`fetch_installer.sh` also checks the build run's attempt.
`test_analyze.py` checks the analysis against run 12's saved record
(`fixtures/run12`).
