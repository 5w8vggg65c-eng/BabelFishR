#!/usr/bin/env bash
# Build BabelFishR.icns from Eric's approved artwork, used as supplied.
#
#   packaging/make_icon.sh [SOURCE.png] [OUTPUT.icns]
#
# The artwork (packaging/icon/BabelFishR-1254.png, 1254 x 1254) is only
# scaled, proportionally, to each size macOS asks for: never cropped, masked,
# padded or recoloured. The script refuses any other file, so a build cannot
# quietly ship a different picture. The .icns is a build product (build/ is
# ignored); build_macos.sh makes it before PyInstaller runs, and
# verify_bundle.sh checks that the app carries exactly this file.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SOURCE="${1:-$ROOT/packaging/icon/BabelFishR-1254.png}"
OUTPUT="${2:-$ROOT/build/icon/BabelFishR.icns}"
EXPECTED_SHA256="e3d1214bdc9828301e0ff447602787a112796e10b33a76c0d4bf075e73f066ee"
EXPECTED_SIDE=1254

fail() { echo "FAIL: $*" >&2; exit 1; }

[[ -f "$SOURCE" ]] || fail "no artwork at $SOURCE"
sha="$(shasum -a 256 "$SOURCE" | awk '{print $1}')"
[[ "$sha" == "$EXPECTED_SHA256" ]] || fail "artwork SHA-256 is $sha, not the approved $EXPECTED_SHA256"
width="$(sips -g pixelWidth "$SOURCE" | awk '/pixelWidth/ {print $2}')"
height="$(sips -g pixelHeight "$SOURCE" | awk '/pixelHeight/ {print $2}')"
[[ "$width" == "$EXPECTED_SIDE" && "$height" == "$EXPECTED_SIDE" ]] \
  || fail "artwork is ${width}x${height}, not ${EXPECTED_SIDE}x${EXPECTED_SIDE}"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
iconset="$work/BabelFishR.iconset"
mkdir -p "$iconset"
# The ten images an .icns carries: 16, 32, 128, 256 and 512 points, each at
# 1x and 2x. A square scaled to a square keeps its proportions.
for points in 16 32 128 256 512; do
  for scale in 1 2; do
    side=$(( points * scale ))
    name="icon_${points}x${points}"
    [[ "$scale" == 2 ]] && name="${name}@2x"
    sips -s format png -z "$side" "$side" "$SOURCE" --out "$iconset/$name.png" >/dev/null
    got="$(sips -g pixelWidth -g pixelHeight "$iconset/$name.png" | awk '/pixel(Width|Height)/ {print $2}' | tr '\n' ' ')"
    [[ "$got" == "$side $side " ]] || fail "$name.png is '$got', not ${side}x${side}"
  done
done

mkdir -p "$(dirname "$OUTPUT")"
iconutil -c icns "$iconset" -o "$OUTPUT"
[[ -s "$OUTPUT" ]] || fail "iconutil produced no icon"
echo "icon: $OUTPUT"
echo "icon sha256: $(shasum -a 256 "$OUTPUT" | awk '{print $1}')"
echo "from artwork sha256: $sha (${width}x${height})"
