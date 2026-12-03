import hashlib
import importlib
import importlib.util
import io
import os
import re
import shutil
import subprocess
import sys
import errno


def safe_print(message: str, file=sys.stderr):
    """Print to stderr, suppressing broken pipe errors."""
    try:
        print(message, file=file, flush=True)
    except (BrokenPipeError, IOError) as e:
        if e.errno != errno.EPIPE:
            raise

# When running inside a PyInstaller bundle, __file__ is in a read-only temp dir.
# Use a writable location under the user's home directory for the audio cache.
if getattr(sys, '_MEIPASS', None):
    AUDIO_CACHE_DIR = os.path.join(os.path.expanduser("~"), ".distillery", "audio_cache")
else:
    AUDIO_CACHE_DIR = os.path.join(os.path.dirname(__file__), "audio_cache")

KOKORO_REPO_ID = "hexgrad/Kokoro-82M"
KOKORO_SIZE_MB = 313

# Canonical list of optional TTS packages installed by the in-app installer.
# Keep in sync with requirements-tts.txt for manual installs.
TTS_PACKAGES = [
    "kokoro>=0.9.2",
    "misaki[en]",
    "spacy>=3.7,<4",
    "en_core_web_sm @ https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl",
    "torch",
    "transformers>=4.40,<5",
    "soundfile==0.12.1",
    "numpy==1.26.4",
]
PACKAGES_DIR = os.path.join(os.path.expanduser("~"), ".distillery", "packages")
PACKAGES_MARKER = os.path.join(PACKAGES_DIR, ".tts_packages_installed")
PACKAGES_SIZE_MB = 650  # approximate download + install size

# Top-level modules that must be importable for TTS to work. Checked with
# find_spec() so the status endpoint never pays the cost of importing torch.
TTS_IMPORT_MODULES = (
    "kokoro",
    "torch",
    "transformers",
    "soundfile",
    "numpy",
    "spacy",
    "en_core_web_sm",
)


def _is_bundled() -> bool:
    """True when running inside a PyInstaller .app bundle."""
    return getattr(sys, '_MEIPASS', None) is not None


def _ensure_packages_on_path():
    """Add the user packages dir to sys.path so kokoro/torch/etc can be imported."""
    if PACKAGES_DIR not in sys.path:
        sys.path.insert(0, PACKAGES_DIR)


def _module_available(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def are_packages_installed() -> bool:
    """Return True if the optional TTS engine packages are importable.

    In a bundled app the packages are pip-installed into PACKAGES_DIR and a
    marker file records that. In a dev checkout they live in the virtualenv,
    so check for the modules directly.
    """
    _ensure_packages_on_path()
    if _is_bundled() and not os.path.isfile(PACKAGES_MARKER):
        return False
    return all(_module_available(name) for name in TTS_IMPORT_MODULES)


def _find_pip_python() -> str:
    """Return an interpreter that can run pip.

    In a PyInstaller bundle sys.executable is the app binary rather than a
    Python interpreter, so fall back to a system Python matching the version
    the app was built with.
    """
    wanted = f"python{sys.version_info.major}.{sys.version_info.minor}"
    candidates = [sys.executable]
    if _is_bundled():
        for name in (wanted, "python3"):
            path = shutil.which(name)
            if path:
                candidates.append(path)

    for candidate in candidates:
        try:
            probe = subprocess.run(
                [candidate, "-m", "pip", "--version"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            return candidate

    raise RuntimeError(
        "Could not find a Python interpreter with pip. "
        "Install Python 3 and pip, then retry."
    )


def install_packages(progress_cb=None):
    """pip-install the optional TTS packages.

    In a bundled app they go into PACKAGES_DIR (the bundle is read-only); in a
    dev checkout they are installed into the active virtualenv.

    progress_cb: callable(message: str, pct: int) — called with status updates.
    """
    if _is_bundled():
        os.makedirs(PACKAGES_DIR, exist_ok=True)

    python = _find_pip_python()
    target_args = ["--target", PACKAGES_DIR] if _is_bundled() else []

    total = len(TTS_PACKAGES)
    for i, pkg in enumerate(TTS_PACKAGES):
        if progress_cb:
            pct = int((i / total) * 90)
            progress_cb(f"Installing {pkg.split('@')[0].strip().split('>')[0].split('=')[0]}…", pct)
        safe_print(f"[TTS] Installing {pkg}")
        result = subprocess.run(
            [
                python, "-m", "pip", "install",
                *target_args,
                "--no-cache-dir",
                "--quiet",
                pkg,
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Failed to install {pkg}:\n{result.stderr[-500:] if result.stderr else 'unknown error'}"
            )

    # In a bundle, the marker tells the next launch that PACKAGES_DIR is ready.
    if _is_bundled():
        with open(PACKAGES_MARKER, "w") as f:
            f.write("ok")

    importlib.invalidate_caches()

    if progress_cb:
        progress_cb("TTS engine installed.", 100)
    safe_print("[TTS] All packages installed successfully.")


def is_model_installed() -> bool:
    """Check if Kokoro model weights exist in the HuggingFace cache without importing kokoro."""
    _ensure_packages_on_path()
    try:
        from huggingface_hub import scan_cache_dir
        info = scan_cache_dir()
        for repo in info.repos:
            if repo.repo_id == KOKORO_REPO_ID and repo.size_on_disk > 10_000_000:
                return True
        return False
    except Exception:
        return False


def download_model(progress_cb=None):
    """Download Kokoro model weights with progress reporting.
    
    progress_cb: callable(downloaded_mb: float, total_mb: float) called periodically.
    """
    _ensure_packages_on_path()
    from huggingface_hub import snapshot_download
    from tqdm import tqdm

    class _ProgressTqdm(tqdm):
        """Custom tqdm class that forwards progress to our callback."""
        def __init__(self, *args, **kwargs):
            kwargs.setdefault("unit", "B")
            kwargs.setdefault("unit_scale", True)
            super().__init__(*args, **kwargs)

        def update(self, n=1):
            super().update(n)
            if progress_cb and self.total:
                downloaded_mb = self.n / (1024 * 1024)
                total_mb = self.total / (1024 * 1024)
                progress_cb(downloaded_mb, total_mb)

    safe_print("[Distillery] Downloading Kokoro model weights...")
    snapshot_download(
        KOKORO_REPO_ID,
        tqdm_class=_ProgressTqdm,
    )
    safe_print("[Distillery] Kokoro model download complete.")


def _cache_path(url_hash: str) -> str:
    os.makedirs(AUDIO_CACHE_DIR, exist_ok=True)
    return os.path.join(AUDIO_CACHE_DIR, f"{url_hash}.mp3")


def is_cached(url_hash: str) -> bool:
    return os.path.isfile(_cache_path(url_hash))


def hash_url(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:16]


SPLIT_PATTERN = r"\n+"


def count_segments(text: str) -> int:
    """Count how many non-empty segments the pipeline will produce."""
    parts = re.split(SPLIT_PATTERN, text)
    return max(1, sum(1 for p in parts if p.strip()))


def generate_audio(text: str, url_hash: str, progress_cb=None) -> str:
    """Generate audio. If progress_cb provided, called with (done, total) after each chunk."""
    cache_file = _cache_path(url_hash)
    if os.path.isfile(cache_file):
        if progress_cb:
            progress_cb(1, 1)
        return cache_file

    _ensure_packages_on_path()
    import numpy as np
    import soundfile as sf
    from kokoro import KPipeline

    pipeline = KPipeline(lang_code="a")
    total = count_segments(text)

    audio_chunks = []
    done = 0
    for _, _, audio in pipeline(text, voice="af_heart", speed=1.0, split_pattern=SPLIT_PATTERN):
        if audio is not None and len(audio) > 0:
            audio_chunks.append(audio)
            done += 1
            if progress_cb:
                progress_cb(done, total)

    if not audio_chunks:
        raise RuntimeError("TTS pipeline produced no audio output.")

    combined = np.concatenate(audio_chunks)

    buf = io.BytesIO()
    sf.write(buf, combined, samplerate=24000, format="MP3")
    buf.seek(0)

    with open(cache_file, "wb") as f:
        f.write(buf.read())

    return cache_file
