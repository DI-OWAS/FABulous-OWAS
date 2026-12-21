#!/usr/bin/env python3
"""Download-and-exec wrapper for a pinned svlint release.

Downloads the pinned svlint archive into a user cache on first call, then execs
svlint with the original arguments. The archive comes straight from the release's
download URL and must match its pinned sha256: no GitHub API call, whose
unauthenticated rate limit fails CI runners on shared IPs.
"""

from __future__ import annotations

import hashlib
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

if platform.system() != "Windows":
    import fcntl
else:
    fcntl = None  # type: ignore[assignment]

SVLINT_VERSION = "v0.9.5"
RELEASE_URL = "https://github.com/dalance/svlint/releases/download/" + SVLINT_VERSION

PLATFORM_NAMES = {
    "Linux": "lnx",
    "Darwin": "mac",
    "Windows": "win",
}

ARCH_NAMES = {
    "x86_64": "x86_64",
    "AMD64": "x86_64",
    "aarch64": "aarch64",
    "arm64": "aarch64",
}

# sha256 of every release asset (the release's own digests); update with SVLINT_VERSION
ASSET_SHA256 = {
    "svlint-v0.9.5-aarch64-mac.zip": (
        "d032be600f0ee04130e0663daa05da3cc562d3d34bbc4305d6b70cb99310c6df"
    ),
    "svlint-v0.9.5-x86_64-lnx.zip": (
        "0bbb3850b8ef604d7ccf25c2b0d2a751154ac2e18b2a12753ae1648f237a8ceb"
    ),
    "svlint-v0.9.5-x86_64-mac.zip": (
        "53838f356862b6492777347999ccf44c1b44bc78f51cb032759b9e17bd213519"
    ),
    "svlint-v0.9.5-x86_64-win.zip": (
        "7ec5c8a1808ca656ff0b4a2d64e42102d696a71fd9e36b51249804b377cc22d4"
    ),
}

DOWNLOAD_ATTEMPTS = 5
DOWNLOAD_BACKOFF_SECONDS = 2.0
# HTTP status codes that indicate a transient failure worth retrying.
TRANSIENT_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


def cache_dir() -> Path:
    """Return the per-version cache directory for the pinned svlint release."""
    root = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(root) / "fabulous-svlint" / SVLINT_VERSION


def asset_name() -> str:
    """Return the release asset for the current platform and architecture."""
    system = platform.system()
    machine = platform.machine()
    if system not in PLATFORM_NAMES:
        sys.exit(f"svlint_wrapper: unsupported platform {system}")
    if machine not in ARCH_NAMES:
        sys.exit(f"svlint_wrapper: unsupported architecture {machine}")
    name = f"svlint-{SVLINT_VERSION}-{ARCH_NAMES[machine]}-{PLATFORM_NAMES[system]}.zip"
    if name not in ASSET_SHA256:
        sys.exit(f"svlint_wrapper: no pinned sha256 for release asset {name}")
    return name


def verify_sha256(archive: Path, name: str) -> None:
    """Exit unless ``archive`` has the pinned sha256 of release asset ``name``."""
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if digest != ASSET_SHA256[name]:
        sys.exit(
            f"svlint_wrapper: {name} has sha256 {digest}, expected {ASSET_SHA256[name]}"
        )


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Serialize concurrent callers (e.g. parallel pre-commit hooks)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        # Windows: skip locking. Concurrent first-run installs may race, but
        # the atomic rename in download() keeps the installed tree consistent.
        yield
        return
    with path.open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def fetch_archive(url: str, dest_dir: Path) -> Path:
    """Download ``url`` to a temp file under ``dest_dir``, retrying transient errors."""
    last_exc: Exception | None = None
    suffix = ".zip" if url.endswith(".zip") else ".tar.gz"
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        msg = f"svlint_wrapper: downloading {url} "
        msg += f"(attempt {attempt}/{DOWNLOAD_ATTEMPTS})\n"
        sys.stderr.write(msg)
        try:
            with (
                urllib.request.urlopen(url, timeout=60) as resp,
                tempfile.NamedTemporaryFile(
                    delete=False, dir=dest_dir, suffix=suffix
                ) as tmp,
            ):
                shutil.copyfileobj(resp, tmp)
                return Path(tmp.name)
        except urllib.error.HTTPError as e:
            last_exc = e
            if e.code not in TRANSIENT_STATUSES:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_exc = e
        time.sleep(DOWNLOAD_BACKOFF_SECONDS * (2 ** (attempt - 1)))
    raise RuntimeError(
        f"svlint_wrapper: download failed after "
        f"{DOWNLOAD_ATTEMPTS} attempts: {last_exc}",
    )


def extract_archive(archive: Path, dest: Path) -> None:
    """Extract a release archive into ``dest``."""
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(dest)
    else:
        with tarfile.open(archive) as tar:
            tar.extractall(dest, filter="data")


def download(dest: Path) -> None:
    """Fetch the svlint release archive, check it and extract it into ``dest``."""
    name = asset_name()
    dest.parent.mkdir(parents=True, exist_ok=True)
    archive = fetch_archive(f"{RELEASE_URL}/{name}", dest.parent)
    staging = Path(tempfile.mkdtemp(dir=dest.parent, prefix=".staging-"))
    try:
        verify_sha256(archive, name)
        extract_archive(archive, staging)
        staging.rename(dest)
    finally:
        archive.unlink(missing_ok=True)
        shutil.rmtree(staging, ignore_errors=True)


def find_cached_binary(prefix: Path) -> Path | None:
    """Return the cached svlint binary if it exists."""
    binary_name = "svlint.exe" if platform.system() == "Windows" else "svlint"
    direct = prefix / "bin" / binary_name
    if direct.exists():
        return direct
    matches = list(prefix.glob(f"**/bin/{binary_name}")) + list(
        prefix.glob(f"**/{binary_name}")
    )
    return matches[0] if matches else None


def ensure_executable(binary: Path) -> Path:
    """Restore execute permission on a cached binary before running it."""
    if platform.system() != "Windows":
        binary.chmod(binary.stat().st_mode | 0o111)
    return binary


def ensure_bin() -> Path:
    """Return the path to svlint, downloading and installing it if missing."""
    system = shutil.which("svlint")
    if system:
        return Path(system)
    prefix = cache_dir() / "install"
    binary = find_cached_binary(prefix)
    if binary:
        return ensure_executable(binary)
    with file_lock(cache_dir() / ".lock"):
        binary = find_cached_binary(prefix)
        if not binary:
            download(prefix)
            binary = find_cached_binary(prefix)
    if not binary:
        sys.exit(f"svlint_wrapper: svlint not found after install in {prefix}")
    return ensure_executable(binary)


def main() -> None:
    """Resolve svlint then exec it with the original argv."""
    binary = ensure_bin()
    os.execv(str(binary), [str(binary), *sys.argv[1:]])


if __name__ == "__main__":
    main()
