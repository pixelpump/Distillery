import hashlib
import importlib
import importlib.util
import json
import os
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
    Python interpreter, so look for a system Python whose version matches the
    one the app was built with. A .app launched from Finder may not inherit
    the shell PATH, so check the usual install locations explicitly too.
    """
    major, minor = sys.version_info.major, sys.version_info.minor
    wanted = f"python{major}.{minor}"
    expected = f"{major}.{minor}"
    candidates: list[str] = []

    if not _is_bundled():
        # Source checkout: the virtualenv interpreter is the right one.
        candidates.append(sys.executable)
    else:
        search_dirs = [
            "/opt/homebrew/bin",
            "/usr/local/bin",
            os.path.expanduser("~/.local/bin"),
            f"/opt/homebrew/opt/python@{major}.{minor}/bin",
        ]
        for directory in search_dirs:
            candidate = os.path.join(directory, wanted)
            if os.path.isfile(candidate):
                candidates.append(candidate)
        for name in (wanted, "python3"):
            path = shutil.which(name)
            if path:
                candidates.append(path)

    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            probe = subprocess.run(
                [candidate, "-c", "import sys, pip; print(f'{sys.version_info.major}.{sys.version_info.minor}')"],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode != 0:
            continue
        if probe.stdout.strip() != expected:
            safe_print(
                f"[TTS] Skipping {candidate}: Python {probe.stdout.strip()} "
                f"does not match the app's Python {expected}."
            )
            continue
        return candidate

    raise RuntimeError(
        f"Could not find Python {expected} with pip. "
        f"Install it (e.g. `brew install python@{major}.{minor}`), then retry."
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


def _generate_audio_in_subprocess(text: str, output_path: str, progress_cb=None) -> None:
    """Generate audio with the system Python so the frozen app's stdlib and
    PyInstaller's module graph are not involved."""
    python = _find_pip_python()
    worker_src = os.path.join(sys._MEIPASS, "tts_worker.py")
    if not os.path.isfile(worker_src):
        raise RuntimeError("TTS worker script is missing from the app bundle.")

    # Run the worker from a clean directory: if Python saw the bundle's
    # Frameworks dir as sys.path[0] it would import the app's partial copies
    # of packages (e.g. pytz) instead of the TTS packages.
    worker_dir = os.path.join(os.path.expanduser("~"), ".distillery", "worker")
    os.makedirs(worker_dir, exist_ok=True)
    worker = os.path.join(worker_dir, "tts_worker.py")
    shutil.copyfile(worker_src, worker)

    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = PACKAGES_DIR + (os.pathsep + existing if existing else "")

    proc = subprocess.Popen(
        [python, worker, output_path],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin and proc.stderr
    proc.stdin.write(text)
    proc.stdin.close()

    error_lines = []
    for raw in proc.stderr:
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            error_lines.append(line)
            safe_print(f"[TTS worker] {line}")
            continue
        if progress_cb and "done" in event:
            progress_cb(event["done"], event.get("total", event["done"]))

    returncode = proc.wait()
    if returncode != 0 or not os.path.isfile(output_path):
        detail = error_lines[-1] if error_lines else f"TTS worker exited with code {returncode}"
        raise RuntimeError(detail)


def generate_audio(text: str, url_hash: str, progress_cb=None) -> str:
    """Generate audio. If progress_cb provided, called with (done, total) after each chunk."""
    cache_file = _cache_path(url_hash)
    if os.path.isfile(cache_file):
        if progress_cb:
            progress_cb(1, 1)
        return cache_file

    if _is_bundled():
        _generate_audio_in_subprocess(text, cache_file, progress_cb)
    else:
        _ensure_packages_on_path()
        from tts_worker import generate_to_file
        generate_to_file(text, cache_file, progress_cb)

    return cache_file
