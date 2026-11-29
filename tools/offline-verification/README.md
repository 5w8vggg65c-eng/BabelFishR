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
5. `run.sh outage` takes the runner's network interface down and up while that
   app keeps running, with the control showing the loss and the return.

Each step is bracketed by marks in `timeline.tsv` and by a marker datagram
from `bfrcal-mark`, so the capture carries the same boundaries. `analyze.py`
keeps only the lines that concern the test's own processes; other processes
on the runner appear as packet counts by name. Raw captures stay on the
runner.
