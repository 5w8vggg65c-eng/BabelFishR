#!/bin/bash
# Fetch the installer artifact by ID from the build run, check it is that
# run's artifact for the expected commit, verify the DMG's SHA-256 against the
# expected value, and mount the DMG read-only. Exports APP (the .app inside
# the mounted DMG) to later steps. Needs GH_TOKEN (actions: read),
# INSTALLER_ARTIFACT_ID, BUILD_RUN_ID, EXPECTED_COMMIT, EXPECTED_DMG_SHA256,
# EVIDENCE.
set -euo pipefail
mkdir -p "$EVIDENCE"
OUT="$EVIDENCE/installer.txt"
WORK="$RUNNER_TEMP/installer"
mkdir -p "$WORK"
cd "$WORK"
API="https://api.github.com/repos/$GITHUB_REPOSITORY/actions/artifacts/$INSTALLER_ARTIFACT_ID"
curl -sSf -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
  "$API" -o artifact.json
python3 - "$BUILD_RUN_ID" "$EXPECTED_COMMIT" <<'PY' | tee "$OUT"
import json, sys
a = json.load(open("artifact.json"))
run = a.get("workflow_run") or {}
print(f"artifact     : {a['id']} {a['name']} ({a['size_in_bytes']} bytes, expired={a['expired']})")
print(f"build run    : {run.get('id')} head {run.get('head_sha')} branch {run.get('head_branch')}")
assert str(run.get("id")) == sys.argv[1], "the artifact is not from the expected build run"
assert run.get("head_sha") == sys.argv[2], "the build run is not at the expected commit"
assert a["name"] == "BabelFishR-macOS-arm64-dmg" and not a["expired"]
PY
# The artifact names its run but not the attempt: the run itself must have
# had exactly the expected attempt (1), at the expected commit.
curl -sSf -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
  "https://api.github.com/repos/$GITHUB_REPOSITORY/actions/runs/$BUILD_RUN_ID" -o build-run.json
python3 - "$BUILD_RUN_ID" "$EXPECTED_COMMIT" "${EXPECTED_RUN_ATTEMPT:-1}" <<'PY' | tee -a "$OUT"
import json, sys
r = json.load(open("build-run.json"))
print(f"build attempt: run {r['id']} attempt {r['run_attempt']} {r['status']}/{r['conclusion']} "
      f"head {r['head_sha']}")
assert str(r["id"]) == sys.argv[1] and r["head_sha"] == sys.argv[2]
assert str(r["run_attempt"]) == sys.argv[3], "the build run is not at the expected attempt"
PY
curl -sSfL -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
  "$API/zip" -o installer.zip
unzip -q -o installer.zip
SHA="$(shasum -a 256 BabelFishR-macOS-arm64.dmg | awk '{print $1}')"
LISTED="$(awk '{print $1}' BabelFishR-macOS-arm64.dmg.sha256)"
{
  echo "zip sha256   : $(shasum -a 256 installer.zip | awk '{print $1}')"
  echo "dmg sha256   : $SHA"
  echo "expected     : $EXPECTED_DMG_SHA256"
  echo "in .sha256   : $LISTED"
} | tee -a "$OUT"
[[ "$SHA" == "$EXPECTED_DMG_SHA256" && "$SHA" == "$LISTED" ]] || {
  echo "::error::the DMG does not have the expected SHA-256"; exit 1; }
MOUNT="$RUNNER_TEMP/dmg"
hdiutil attach -nobrowse -readonly -mountpoint "$MOUNT" BabelFishR-macOS-arm64.dmg | tee -a "$OUT"
APP="$MOUNT/BabelFishR.app"
[[ -x "$APP/Contents/MacOS/BabelFishR" ]] || { echo "::error::no executable in $APP"; exit 1; }
{
  echo "app          : $APP"
  echo "executable sha256: $(shasum -a 256 "$APP/Contents/MacOS/BabelFishR" | awk '{print $1}')"
  echo "bundle version: $(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$APP/Contents/Info.plist" 2>&1)"
  codesign -dv "$APP" 2>&1 | sed 's/^/codesign: /'
} | tee -a "$OUT"
echo "APP=$APP" >> "$GITHUB_ENV"
