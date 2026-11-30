#!/usr/bin/env bash
# Build BabelFishR.app on macOS. Run from the repository root.
#
# The venv is created clean, so every dependency the build and the test step
# need must be installed here explicitly - including the dev extra that
# provides pytest. An earlier version installed only the runtime extras and
# then invoked pytest, which fails immediately in a clean environment.
#
# Environment:
#   BABELFISHR_BUILD_VENV   venv location (default .venv-build)
#   BABELFISHR_SKIP_TESTS   1 to skip the suite (never set this for a release)
#   BABELFISHR_REPORT_DIR   where the test report and build log are written
#   BABELFISHR_MAKE_DMG     1 to also build the distributable disk image
#   CODESIGN_IDENTITY       Developer ID common name; unset means ad-hoc
set -euo pipefail

if [[ "$(uname)" != "Darwin" ]]; then
  echo "This builds a macOS .app and must run on macOS." >&2
  exit 1
fi

ARCH="$(uname -m)"
echo "==> Architecture: $ARCH"
if [[ "$ARCH" != "arm64" ]]; then
  echo "WARNING: building on $ARCH. The Apple Silicon release must be built on" >&2
  echo "         an arm64 machine; do not label this artifact arm64." >&2
fi

# Phase timings, printed as the build goes. Without these, "the build step
# took 27 minutes" is all anyone knows, which is not enough to act on.
BUILD_STARTED="$(date +%s)"
phase() {
  printf '==> [%5ss] %s\n' "$(( $(date +%s) - BUILD_STARTED ))" "$*"
}

VENV="${BABELFISHR_BUILD_VENV:-.venv-build}"
SKIP_TESTS="${BABELFISHR_SKIP_TESTS:-0}"
REPORT_DIR="${BABELFISHR_REPORT_DIR:-build-reports}"
mkdir -p "$REPORT_DIR"
REPORT_DIR="$(cd "$REPORT_DIR" && pwd)"

phase "Python: $(python3 --version)"
rm -rf "$VENV"
python3 -m venv "$VENV"
# shellcheck disable=SC1091
source "$VENV/bin/activate"

phase "Installing runtime, GUI, engine, dev and packaging dependencies from the lock"
# Every third-party distribution comes from the hash-pinned lock, read-only:
# --require-hashes refuses any file whose sha256 is not in the lock,
# --no-deps stops pip resolving (and fetching) anything the lock does not
# name, and --only-binary refuses to run an sdist's build code. The lock is
# generated for macOS arm64 / CPython 3.12; packaging/SUPPLY_CHAIN.md says how
# it was produced and how to refresh it. pip itself is the one bundled with
# the Python that made the venv - it is not upgraded from the network.
LOCK="packaging/requirements-macos-arm64.txt"
[[ -f "$LOCK" ]] || { echo "build failed: $LOCK is missing" >&2; exit 1; }
python -m pip install --require-hashes --no-deps --only-binary :all: -r "$LOCK"
# Then the project itself, from this checkout. 'dev' carries pytest and
# 'packaging' carries pyinstaller; both come from the lock above. --no-index
# and --no-deps mean this step cannot download anything, and
# --no-build-isolation builds it with the locked setuptools and wheel.
python -m pip install --no-deps --no-index --no-build-isolation -e ".[gui,audio,asr,translate,dev,packaging]"
# --no-deps trusts the lock to be complete; this proves it is.
python -m pip check

phase "Verifying the build toolchain is actually present"
python -c "import pytest, PyInstaller, PySide6; print('pytest', pytest.__version__)"
python -c "import PyInstaller; print('pyinstaller', PyInstaller.__version__)"
python -m pip freeze > "$REPORT_DIR/build-environment.txt"

if [[ "$SKIP_TESTS" == "1" ]]; then
  echo "==> Skipping tests (BABELFISHR_SKIP_TESTS=1)"
  echo "TESTS SKIPPED - BABELFISHR_SKIP_TESTS=1" > "$REPORT_DIR/test-report.txt"
else
  phase "Running the full deterministic test suite before packaging"
  # The WHOLE suite, not a marker subset. Most of the original regression
  # coverage (capture invariant, pipeline, storage, CLI, acceptance) predates
  # the `unit` marker, so `-m unit` collected well under half of it and the
  # build was verifying far less than it appeared to.
  #
  # Tests that genuinely need hardware, real models or a real dsd-neo binary
  # skip themselves honestly, so a plain run is both complete and portable.
  #
  # Field assets live in Application Support and must not be touched by a
  # build; point the suite at a scratch home so it cannot write there.
  #
  # `set -o pipefail` is on, so a failing pytest still fails the build even
  # though its output goes through tee.
  # --timeout turns a hung test into a failure naming the test, rather than a
  # build step that sits there. --durations shows the slow ones either way.
  # -v names each test as it starts, so a live log shows where a run is.
  # pytest-timeout's thread method needs the GIL, so a test stuck in native
  # code holding it is never reported (macOS run 29 sat silent until the job
  # limit). pytest's own faulthandler_timeout dumps every thread's stack from
  # a C thread instead, and faulthandler_exit_on_timeout then ends the run,
  # so this step fails and the always() report upload keeps the evidence.
  # It is set above --timeout, so ordinary timeouts are still reported by
  # pytest-timeout first.
  BABELFISHR_HOME="$(mktemp -d)/BabelFishR-buildtest" python -m pytest -v -rs \
    --timeout="${BABELFISHR_TEST_TIMEOUT:-120}" --timeout-method=thread \
    -o faulthandler_timeout="${BABELFISHR_FAULTHANDLER_TIMEOUT:-240}" \
    -o faulthandler_exit_on_timeout=true \
    --durations=15 \
    --junitxml="$REPORT_DIR/junit.xml" 2>&1 | tee "$REPORT_DIR/test-report.txt"
fi

phase "Building the app bundle"
rm -rf build dist
# The app icon first: Eric's approved artwork, scaled as supplied, checked by
# its SHA-256 (packaging/make_icon.sh). The spec refuses to build without it.
ICON="build/icon/BabelFishR.icns"
./packaging/make_icon.sh packaging/icon/BabelFishR-1254.png "$ICON" \
  2>&1 | tee "$REPORT_DIR/app-icon.txt"
pyinstaller packaging/babelfishr.spec --noconfirm

APP="dist/BabelFishR.app"
UNINSTALLER="dist/Uninstall BabelFishR.app"
[[ -d "$APP" ]] || { echo "build failed: $APP not produced" >&2; exit 1; }
# The spec builds both bundles. A release without the uninstaller would leave
# operators no supported way to remove models and recordings.
[[ -d "$UNINSTALLER" ]] || {
  echo "build failed: $UNINSTALLER not produced" >&2; exit 1; }

phase "Verifying the bundle (metadata and a real launch)"
# Fatal: `set -e` plus a non-zero exit from verify_bundle.sh stops the build.
# A bundle that cannot start must never reach signing or notarization.
./packaging/verify_bundle.sh "$APP" "$ICON" 2>&1 | tee "$REPORT_DIR/bundle-verification.txt"

phase "Verifying the uninstaller bundle"
UNINSTALLER_BIN="$UNINSTALLER/Contents/MacOS/UninstallBabelFishR"
[[ -x "$UNINSTALLER_BIN" ]] || {
  echo "FAIL: $UNINSTALLER has no executable" >&2; exit 1; }
if /usr/libexec/PlistBuddy -c 'Print :NSMicrophoneUsageDescription' \
     "$UNINSTALLER/Contents/Info.plist" >/dev/null 2>&1; then
  echo "FAIL: the uninstaller declares a microphone usage string; it must not" >&2
  exit 1
fi
/usr/libexec/PlistBuddy -c 'Print :CFBundleIdentifier' \
  "$UNINSTALLER/Contents/Info.plist" | grep -qx 'org.babelfishr.uninstaller' || {
  echo "FAIL: the uninstaller has the wrong bundle identifier" >&2; exit 1; }

# A real, non-destructive exercise of the packaged uninstaller: it computes
# the removal plan and proves a dry run changes nothing. Pointed at a scratch
# home so it cannot see - let alone touch - the build machine's own data.
UNINSTALL_PROBE="$(mktemp -d)/probe-home"
mkdir -p "$UNINSTALL_PROBE/Library/Application Support/BabelFishR/Recordings"
"$UNINSTALLER_BIN" --selftest-dry-run "$UNINSTALL_PROBE" 2>&1 \
  | tee "$REPORT_DIR/uninstaller-dry-run.txt"
[[ -d "$UNINSTALL_PROBE/Library/Application Support/BabelFishR/Recordings" ]] || {
  echo "FAIL: the uninstaller dry run deleted something" >&2; exit 1; }
rm -rf "$UNINSTALL_PROBE"

phase "Signing"
# Always signed: with a Developer ID when one is configured, ad-hoc otherwise.
# An unsigned bundle has no stable code identity, so macOS cannot remember a
# microphone permission grant for it.
./packaging/sign_macos.sh "$APP" "$REPORT_DIR/signing-status.txt"
# The uninstaller is signed with its own entitlements, which omit the
# microphone. sign_macos.sh fails outright if the sealed signature carries it.
./packaging/sign_macos.sh "$UNINSTALLER" \
  "$REPORT_DIR/signing-status-uninstaller.txt" \
  packaging/uninstaller_entitlements.plist

phase "Proving the signed bundle is standalone"
# After signing, because signing is the last thing that can break a bundle.
./packaging/verify_independence.sh "$APP" 2>&1 \
  | tee "$REPORT_DIR/independence-report.txt"

if [[ "${BABELFISHR_MAKE_DMG:-0}" == "1" ]]; then
  phase "Building the disk image"
  ./packaging/make_dmg.sh "$APP" "dist/BabelFishR-macOS-${ARCH}.dmg" "$UNINSTALLER"
fi

echo
phase "Built $APP and $UNINSTALLER"
echo "    Reports in $REPORT_DIR"
echo "    Field assets in ~/Library/Application Support/BabelFishR were not touched."
