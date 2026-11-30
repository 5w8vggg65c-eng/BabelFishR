"""The app icon: Eric's approved artwork, as supplied, on BabelFishR.app only.

The artwork is committed byte for byte (packaging/icon/BabelFishR-1254.png,
SHA-256 e3d1214b...f066ee, 1254 x 1254). packaging/make_icon.sh scales it
proportionally into an .icns - never cropped, masked or padded - and refuses
any other file; build_macos.sh runs it before PyInstaller; the spec requires
it for the app and gives the uninstaller the generic icon; verify_bundle.sh
checks that the built bundle names it and carries exactly that file.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import plistlib
import shutil
import struct
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"
ARTWORK = PACKAGING / "icon" / "BabelFishR-1254.png"
APPROVED_SHA256 = "e3d1214bdc9828301e0ff447602787a112796e10b33a76c0d4bf075e73f066ee"

pytestmark = pytest.mark.unit


def test_the_approved_artwork_is_committed_unchanged():
    data = ARTWORK.read_bytes()
    assert hashlib.sha256(data).hexdigest() == APPROVED_SHA256
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])          # IHDR
    assert (width, height) == (1254, 1254)


def test_the_icon_script_refuses_anything_but_the_approved_artwork():
    script = (PACKAGING / "make_icon.sh").read_text(encoding="utf-8")
    assert APPROVED_SHA256 in script
    assert "EXPECTED_SIDE=1254" in script
    assert os.access(PACKAGING / "make_icon.sh", os.X_OK)
    # Scaled only: no cropping, padding or masking tools in the pipeline.
    for forbidden in ("--cropToHeightWidth", "-c ", "--padToHeightWidth", "-p "):
        assert f"sips {forbidden}" not in script
    bash = shutil.which("bash")
    if bash:
        result = subprocess.run([bash, "-n", str(PACKAGING / "make_icon.sh")],
                                capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr


def test_the_spec_requires_the_icon_for_the_app_and_not_the_uninstaller():
    spec = (PACKAGING / "babelfishr.spec").read_text(encoding="utf-8")
    assert 'ICON = ROOT / "build" / "icon" / "BabelFishR.icns"' in spec
    assert "ICON.exists()" not in spec, "a missing icon must stop the build"
    app_part, uninstaller_part = spec.split("uninstaller_analysis = Analysis(", 1)
    assert app_part.count("icon=str(ICON)") == 2          # EXE and BUNDLE
    assert "icon=str(ICON)" not in uninstaller_part
    assert uninstaller_part.count("icon=None") == 2


def test_the_build_makes_the_icon_before_pyinstaller_and_verifies_it():
    script = (PACKAGING / "build_macos.sh").read_text(encoding="utf-8")
    make = script.index("./packaging/make_icon.sh")
    clean = script.index("rm -rf build dist")
    pyinstaller = script.index("pyinstaller packaging/babelfishr.spec")
    assert clean < make < pyinstaller, "the icon must be made after cleaning, before PyInstaller"
    assert './packaging/verify_bundle.sh "$APP" "$ICON"' in script


def _bundle(tmp_path, icon_bytes=None, icon_file="BabelFishR.icns"):
    app = tmp_path / "icon.app"
    binary = app / "Contents" / "MacOS" / "BabelFishR"
    binary.parent.mkdir(parents=True)
    binary.write_text('#!/bin/sh\n[ "$1" = "--selftest-import" ] && echo ok\nexit 0\n')
    binary.chmod(0o755)
    info = {"CFBundleIdentifier": "org.babelfishr.app.test", "CFBundleName": "BabelFishR",
            "CFBundleExecutable": "BabelFishR", "CFBundleShortVersionString": "0.0.0",
            "NSMicrophoneUsageDescription": "test stub"}
    if icon_file:
        info["CFBundleIconFile"] = icon_file
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(info))
    if icon_bytes is not None:
        resources = app / "Contents" / "Resources"
        resources.mkdir(parents=True)
        (resources / "BabelFishR.icns").write_bytes(icon_bytes)
    return app


def _verify(app, expected):
    return subprocess.run(["bash", str(PACKAGING / "verify_bundle.sh"), str(app), str(expected)],
                          cwd=str(ROOT), capture_output=True, text=True, check=False)


def test_verify_bundle_accepts_exactly_the_built_icon(tmp_path):
    expected = tmp_path / "BabelFishR.icns"
    expected.write_bytes(b"icns built from the approved artwork")
    result = _verify(_bundle(tmp_path, expected.read_bytes()), expected)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "carries the approved icon" in result.stdout


@pytest.mark.parametrize("problem", ["different", "missing", "unnamed"])
def test_verify_bundle_refuses_a_wrong_or_missing_icon(tmp_path, problem):
    if problem == "unnamed" and not os.path.exists("/usr/libexec/PlistBuddy"):
        pytest.skip("the Info.plist icon name is read with PlistBuddy (macOS)")
    expected = tmp_path / "BabelFishR.icns"
    expected.write_bytes(b"icns built from the approved artwork")
    icon = {"different": b"the generic icon", "missing": None,
            "unnamed": expected.read_bytes()}[problem]
    app = _bundle(tmp_path, icon, icon_file="icon-windowed.icns" if problem == "unnamed"
                  else "BabelFishR.icns")
    result = _verify(app, expected)
    assert result.returncode != 0, result.stdout
    assert "icon" in result.stderr


@pytest.mark.skipif(not (shutil.which("sips") and shutil.which("iconutil")),
                    reason="sips and iconutil are macOS tools")
def test_the_icon_is_built_from_the_artwork_at_every_size(tmp_path):
    out = tmp_path / "BabelFishR.icns"
    result = subprocess.run([str(PACKAGING / "make_icon.sh"), str(ARTWORK), str(out)],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    again = tmp_path / "again.icns"
    subprocess.run([str(PACKAGING / "make_icon.sh"), str(ARTWORK), str(again)],
                   capture_output=True, text=True, check=True)
    assert out.read_bytes() == again.read_bytes(), "the icon build is deterministic"
    iconset = tmp_path / "out.iconset"
    subprocess.run(["iconutil", "-c", "iconset", str(out), "-o", str(iconset)], check=True)
    sides = set()
    for png in iconset.glob("*.png"):
        width, height = struct.unpack(">II", png.read_bytes()[16:24])
        assert width == height
        sides.add(width)
    assert sides == {16, 32, 64, 128, 256, 512, 1024}

    # Anything but the approved artwork is refused.
    other = tmp_path / "other.png"
    other.write_bytes(ARTWORK.read_bytes()[:-1] + b"\x00")
    refused = subprocess.run([str(PACKAGING / "make_icon.sh"), str(other), str(tmp_path / "x.icns")],
                             capture_output=True, text=True, check=False)
    assert refused.returncode != 0 and "not the approved" in refused.stderr
