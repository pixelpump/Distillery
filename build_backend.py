#!/usr/bin/env python3
"""
Build Distillery as a macOS menu bar .app using PyInstaller + rumps.
Produces: dist/Distillery.app  (no terminal window, LSUIElement=true)
"""
import os
import plistlib
import subprocess
import sys

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "Distillery"
DIST_DIR = os.path.join(PROJECT_DIR, "dist")
BUILD_DIR = os.path.join(PROJECT_DIR, "build", "pyinstaller")
SPEC_DIR = os.path.join(PROJECT_DIR, "build")
APP_PATH = os.path.join(DIST_DIR, f"{APP_NAME}.app")
ICON_ICNS = os.path.join(PROJECT_DIR, "src-tauri", "icons", "icon.icns")


def build():
    print(f"[build] Building {APP_NAME}.app with PyInstaller...")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--windowed",           # no terminal window (.app bundle)
        "--name", APP_NAME,
        "--distpath", DIST_DIR,
        "--workpath", BUILD_DIR,
        "--noconfirm",
        "--specpath", SPEC_DIR,
        "--add-data", f"{os.path.join(PROJECT_DIR, 'static')}{os.pathsep}static",
        "--add-data", f"{os.path.join(PROJECT_DIR, 'extension')}{os.pathsep}extension",
        "--add-data", f"{os.path.join(PROJECT_DIR, 'tts_worker.py')}{os.pathsep}.",
        # audio_cache is NOT bundled — it lives at ~/.distillery/audio_cache at runtime
        "--hidden-import", "main",
        "--hidden-import", "reader",
        "--hidden-import", "tts",
        "--hidden-import", "uvicorn",
        "--hidden-import", "uvicorn.logging",
        "--hidden-import", "uvicorn.protocols",
        "--hidden-import", "uvicorn.protocols.http",
        "--hidden-import", "uvicorn.protocols.http.auto",
        "--hidden-import", "uvicorn.protocols.websockets",
        "--hidden-import", "uvicorn.protocols.websockets.auto",
        "--hidden-import", "uvicorn.lifespan",
        "--hidden-import", "uvicorn.lifespan.on",
        "--hidden-import", "trafilatura",
        "--collect-data", "trafilatura",
        # TTS packages are installed at runtime, so PyInstaller's static
        # analysis can't see their stdlib imports. ctypes/ctypes.util are used
        # by truststore (huggingface_hub), soundfile, and torch.
        "--collect-submodules", "ctypes",
        "--hidden-import", "rumps",
        # TTS packages (torch, kokoro, spacy, misaki, soundfile, numpy, etc.) are NOT
        # bundled — they are lazy-installed at runtime into ~/.distillery/packages/
        "--exclude-module", "torch",
        "--exclude-module", "kokoro",
        "--exclude-module", "spacy",
        "--exclude-module", "misaki",
        "--exclude-module", "transformers",
        "--exclude-module", "soundfile",
        "--exclude-module", "_soundfile_data",
        "--exclude-module", "espeakng_loader",
        "--exclude-module", "torchvision",
        "--exclude-module", "torchaudio",
        "--exclude-module", "triton",
        "--exclude-module", "hf_xet",
    ]

    if os.path.exists(ICON_ICNS):
        cmd += ["--icon", ICON_ICNS]

    cmd.append(os.path.join(PROJECT_DIR, "menu_bar.py"))

    subprocess.run(cmd, check=True, cwd=PROJECT_DIR)

    strip_bundle()
    patch_plist()
    resign_bundle()

    size_mb = get_dir_size(APP_PATH) / (1024 * 1024)
    print(f"[build] App bundle: {APP_PATH}")
    print(f"[build] Size: {size_mb:.1f} MB")
    print(f"[build] Done. To install: rsync -a --delete dist/{APP_NAME}.app /Applications/")


def strip_bundle():
    """Remove any straggler TTS/ML dirs that PyInstaller may still copy
    despite --exclude-module flags (data files aren't always filtered)."""
    import shutil

    resources = os.path.join(APP_PATH, "Contents", "Resources")
    frameworks = os.path.join(APP_PATH, "Contents", "Frameworks")

    # These should not be in the bundle at all — remove if present
    straggler_dirs = [
        (frameworks, "torch"),
        (frameworks, "hf_xet"),
        (frameworks, "_soundfile_data"),
        (frameworks, "numpy"),
        (frameworks, "PIL"),
        (resources, "torch"),
        (resources, "transformers"),
        (resources, "spacy"),
        (resources, "misaki"),
        (resources, "kokoro"),
        (resources, "espeakng_loader"),
        (resources, "en_core_web_sm"),
        (resources, "language_tags"),
        (resources, "babel"),
        (resources, "audio_cache"),
        (resources, "hf_xet"),
    ]
    removed = 0
    for base, name in straggler_dirs:
        path = os.path.join(base, name)
        if os.path.isdir(path):
            size_mb = get_dir_size(path) / (1024 * 1024)
            shutil.rmtree(path)
            print(f"[strip] Removed {name} ({size_mb:.1f} MB)")
            removed += 1

    if removed == 0:
        print("[strip] No straggler dirs found — bundle is clean.")

    # PyInstaller links Resources/<name> -> ../Frameworks/<name>. Removing the
    # targets above leaves dangling symlinks, which make codesign fail.
    dangling = 0
    for dirpath, dirnames, filenames in os.walk(APP_PATH):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            if os.path.islink(p) and not os.path.exists(p):
                os.unlink(p)
                dangling += 1
    if dangling:
        print(f"[strip] Removed {dangling} dangling symlinks")

    after_mb = get_dir_size(APP_PATH) / (1024 * 1024)
    print(f"[strip] Bundle size after stripping: {after_mb:.1f} MB")


def patch_plist():
    """Set LSUIElement=true so the app has no Dock icon — menu bar only."""
    plist_path = os.path.join(APP_PATH, "Contents", "Info.plist")
    if not os.path.exists(plist_path):
        print("[build] Warning: Info.plist not found, skipping LSUIElement patch")
        return

    with open(plist_path, "rb") as f:
        plist = plistlib.load(f)

    plist["LSUIElement"] = True
    plist["NSHighResolutionCapable"] = True

    with open(plist_path, "wb") as f:
        plistlib.dump(plist, f)

    print("[build] Patched Info.plist: LSUIElement=true (menu bar only, no Dock icon)")


def resign_bundle():
    """Re-apply an ad-hoc signature. PyInstaller signs the bundle, but
    strip_bundle() and patch_plist() modify it afterwards, which invalidates
    the seal. On Apple Silicon an invalid signature makes macOS refuse to
    launch the app ("Distillery is damaged and can't be opened")."""
    subprocess.run(
        ["codesign", "--force", "--deep", "--sign", "-", APP_PATH],
        check=True,
    )
    subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", "--verbose=2", APP_PATH],
        check=True,
    )
    print("[build] Re-signed bundle (ad-hoc) and verified signature")


def get_dir_size(path):
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                total += os.path.getsize(fp)
    return total


if __name__ == "__main__":
    build()
