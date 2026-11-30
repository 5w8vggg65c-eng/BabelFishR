# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the BabelFishR macOS application bundle.

Build (on macOS, from the repository root):

    pip install -e ".[gui,audio,asr,translate]" pyinstaller
    pyinstaller packaging/babelfishr.spec --noconfirm

The result is dist/BabelFishR.app and "dist/Uninstall BabelFishR.app".

Two bundles, deliberately. The uninstaller is a separate double-clickable
application with its own identifier and its own entitlements - in particular
it does NOT request the microphone. Removal must not live behind a menu item
inside an app that is one misclick away from deleting a day of recordings.

Deliberately NOT bundled: the Whisper model and Argos language packs. They are
large, they are chosen by the operator, and - most importantly - they live in
Application Support so that reinstalling or upgrading the app cannot delete
them. `babelfishr prepare-field` puts them there.
"""

import pathlib
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = pathlib.Path(SPECPATH).parent
# Eric's approved artwork, built into an .icns by packaging/make_icon.sh
# (build_macos.sh runs it first). Required: a build without it would ship the
# generic placeholder again. Only BabelFishR.app carries it; the uninstaller
# keeps the generic icon so the two bundles on the disk image never look the
# same.
ICON = ROOT / "build" / "icon" / "BabelFishR.icns"
if not ICON.is_file():
    raise SystemExit(
        f"the app icon is missing ({ICON}). Run packaging/make_icon.sh first; "
        "build_macos.sh does.")

hidden = collect_submodules("babelfishr")
datas = []

# certifi's cacert.pem, explicitly. Without a CA bundle inside the bundle the
# frozen app has no trust store at all - macOS keeps its roots in the Keychain,
# not in a PEM file OpenSSL can read - and every HTTPS download fails with
# "unable to get local issuer certificate". A real Mac proved that the hard
# way. This is not left to an implicit hook.
try:
    import certifi

    datas += [(certifi.where(), "certifi")]
    hidden += ["certifi"]
except Exception as exc:  # noqa: BLE001
    raise SystemExit(
        "certifi is required to build a working bundle: without its CA data "
        "the packaged app cannot complete any HTTPS download. "
        f"(pip install certifi)  [{exc}]")

# SOCKS proxy support, explicitly. huggingface_hub's client (httpx2 over
# httpcore2) reads the system proxy settings and, with ALL_PROXY=socks5h://
# configured, refuses to start without socksio; httpcore2 imports it lazily,
# so it is named here rather than left to import analysis. A Mac behind a
# SOCKS proxy could not download any model from Preview 11.
try:
    import socksio  # noqa: F401

    hidden += collect_submodules("socksio")
    for package in ("httpcore2", "httpx2"):
        hidden += [m for m in collect_submodules(package) if "socks" in m]
except Exception as exc:  # noqa: BLE001
    raise SystemExit(
        "socksio is required to build a working bundle: behind a SOCKS proxy "
        "the packaged app cannot reach the model hub without it. "
        f"(pip install socksio)  [{exc}]")

# The IANA time zone database, explicitly: zoneinfo reads it for the named
# regions in Session Options (Denver, Kathmandu, ...). The frozen app must
# not depend on the build machine's or the user's system copy.
try:
    import tzdata  # noqa: F401

    datas += collect_data_files("tzdata")
    hidden += collect_submodules("tzdata")
except Exception as exc:  # noqa: BLE001
    raise SystemExit(
        "tzdata is required to build a working bundle: without it the named "
        f"time zone regions cannot be shown. (pip install tzdata)  [{exc}]")

# Optional engines: include when installed, so a prepared machine can build a
# self-contained app, but never fail the build when they are absent.
for package in ("faster_whisper", "argostranslate", "ctranslate2"):
    try:
        datas += collect_data_files(package)
        hidden += collect_submodules(package)
    except Exception:  # noqa: BLE001 - optional extras
        pass

# Qt's macOS permission backend (plugins/permissions), explicitly: without
# it QCoreApplication.checkPermission cannot read the microphone decision,
# and readiness could only say "unknown". Reading it never shows a dialog.
binaries = []
try:
    from PySide6 import QtCore as _QtCore

    _permissions = pathlib.Path(_QtCore.QLibraryInfo.path(
        _QtCore.QLibraryInfo.LibraryPath.PluginsPath)) / "permissions"
    if _permissions.is_dir():
        binaries += [(str(p), "PySide6/Qt/plugins/permissions")
                     for p in _permissions.iterdir() if p.is_file()]
except Exception:  # noqa: BLE001 - reported by readiness as "unknown"
    pass

analysis = Analysis(
    [str(ROOT / "packaging" / "app_entry.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    runtime_hooks=[],
    # KingFishR is a separate product: never bundled into BabelFishR, even
    # when it is installed in the build environment.
    excludes=["tkinter", "matplotlib", "PySide6.QtWebEngineCore", "kingfishr"],
    noarchive=False,
)

pyz = PYZ(analysis.pure, analysis.zipped_data)

exe = EXE(
    pyz, analysis.scripts, [],
    exclude_binaries=True,
    name="BabelFishR",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    target_arch=None,          # build natively; arm64 on Apple silicon
    codesign_identity=None,    # see docs/MACOS_PACKAGING.md
    entitlements_file=str(ROOT / "packaging" / "entitlements.plist"),
    icon=str(ICON),
)

collected = COLLECT(
    exe, analysis.binaries, analysis.datas,
    strip=False, upx=False, name="BabelFishR",
)

app = BUNDLE(
    collected,
    name="BabelFishR.app",
    icon=str(ICON),
    bundle_identifier="org.babelfishr.app",
    info_plist={
        "CFBundleName": "BabelFishR",
        "CFBundleDisplayName": "BabelFishR",
        "CFBundleShortVersionString": "0.3.0",
        "CFBundleVersion": "0.3.0",
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        # macOS refuses audio input without this string, and shows it verbatim
        # in the permission prompt.
        "NSMicrophoneUsageDescription":
            "BabelFishR records received radio audio from the audio input you "
            "select, so it can transcribe and translate transmissions. It is "
            "receive-only and never transmits.",
        # Follow the system light/dark appearance rather than forcing one.
        "NSRequiresAquaSystemAppearance": False,
        "LSApplicationCategoryType": "public.app-category.utilities",
        "CFBundleDocumentTypes": [],
    },
)


# --------------------------------------------------------------------------
# Uninstall BabelFishR.app
#
# Its own Analysis: it needs babelfishr.uninstall and Qt, and nothing else.
# No faster_whisper, no ctranslate2, no argostranslate, no audio stack - a
# program whose only job is deleting files has no business carrying an
# inference runtime. Its entitlements file omits the microphone entirely.

uninstaller_analysis = Analysis(
    [str(ROOT / "packaging" / "uninstaller_entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=[
        "babelfishr",
        "babelfishr.uninstall",
        "babelfishr.ui.uninstall_window",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "tkinter", "matplotlib", "PySide6.QtWebEngineCore",
        "faster_whisper", "ctranslate2", "argostranslate", "sounddevice",
        "torch",
    ],
    noarchive=False,
)

uninstaller_pyz = PYZ(uninstaller_analysis.pure, uninstaller_analysis.zipped_data)

uninstaller_exe = EXE(
    uninstaller_pyz, uninstaller_analysis.scripts, [],
    exclude_binaries=True,
    name="UninstallBabelFishR",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=str(ROOT / "packaging" / "uninstaller_entitlements.plist"),
    icon=None,                 # the generic icon: never mistaken for the app
)

uninstaller_collected = COLLECT(
    uninstaller_exe, uninstaller_analysis.binaries, uninstaller_analysis.datas,
    strip=False, upx=False, name="UninstallBabelFishR",
)

uninstaller_app = BUNDLE(
    uninstaller_collected,
    name="Uninstall BabelFishR.app",
    icon=None,
    bundle_identifier="org.babelfishr.uninstaller",
    info_plist={
        "CFBundleName": "Uninstall BabelFishR",
        "CFBundleDisplayName": "Uninstall BabelFishR",
        "CFBundleShortVersionString": "0.3.0",
        "CFBundleVersion": "0.3.0",
        "LSMinimumSystemVersion": "12.0",
        "NSHighResolutionCapable": True,
        "NSRequiresAquaSystemAppearance": False,
        "LSApplicationCategoryType": "public.app-category.utilities",
        # No NSMicrophoneUsageDescription: the uninstaller never records, so
        # it must never be able to prompt for the microphone.
        "CFBundleDocumentTypes": [],
    },
)
