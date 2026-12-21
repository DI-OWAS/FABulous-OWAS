"""Tests for the svlint download wrapper (offline: urlopen is mocked)."""

import hashlib
import importlib.util
import io
import zipfile
from pathlib import Path
from types import ModuleType

import pytest
from pytest_mock import MockerFixture, MockType

WRAPPER = Path(__file__).parents[2] / "scripts" / "svlint_wrapper.py"
LINUX_ASSET = "svlint-v0.9.5-x86_64-lnx.zip"


@pytest.fixture
def wrapper() -> ModuleType:
    """The wrapper script, loaded as a module (scripts/ is no package)."""
    spec = importlib.util.spec_from_file_location("svlint_wrapper", WRAPPER)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _on(mocker: MockerFixture, system: str, machine: str) -> None:
    mocker.patch("platform.system", return_value=system)
    mocker.patch("platform.machine", return_value=machine)


@pytest.mark.parametrize(
    ("system", "machine", "asset"),
    [
        ("Linux", "x86_64", LINUX_ASSET),
        ("Darwin", "x86_64", "svlint-v0.9.5-x86_64-mac.zip"),
        ("Darwin", "arm64", "svlint-v0.9.5-aarch64-mac.zip"),
        ("Windows", "AMD64", "svlint-v0.9.5-x86_64-win.zip"),
    ],
)
def test_asset_name(
    wrapper: ModuleType, mocker: MockerFixture, system: str, machine: str, asset: str
) -> None:
    """Every platform with a release asset maps to it, and it has a pinned hash."""
    _on(mocker, system, machine)
    assert wrapper.asset_name() == asset
    assert len(wrapper.ASSET_SHA256[asset]) == 64


@pytest.mark.parametrize(
    ("system", "machine", "message"),
    [
        ("Linux", "aarch64", "svlint-v0.9.5-aarch64-lnx.zip"),  # no Linux ARM asset
        ("FreeBSD", "x86_64", "unsupported platform"),
        ("Linux", "riscv64", "unsupported architecture"),
    ],
)
def test_asset_name_rejects(
    wrapper: ModuleType, mocker: MockerFixture, system: str, machine: str, message: str
) -> None:
    """A platform without a release asset stops the wrapper."""
    _on(mocker, system, machine)
    with pytest.raises(SystemExit, match=message):
        wrapper.asset_name()


def _release_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bin/svlint", "#!/bin/sh\n")
    return buf.getvalue()


def _serve(wrapper: ModuleType, mocker: MockerFixture, data: bytes) -> MockType:
    return mocker.patch.object(
        wrapper.urllib.request,
        "urlopen",
        side_effect=lambda *_a, **_k: io.BytesIO(data),
    )


def test_download_checks_the_pinned_hash(
    wrapper: ModuleType, mocker: MockerFixture, tmp_path: Path
) -> None:
    """The asset comes from the release download URL, never the API, and installs."""
    _on(mocker, "Linux", "x86_64")
    data = _release_zip()
    mocker.patch.dict(
        wrapper.ASSET_SHA256, {LINUX_ASSET: hashlib.sha256(data).hexdigest()}
    )
    urlopen = _serve(wrapper, mocker, data)
    dest = tmp_path / "cache" / "install"
    wrapper.download(dest)
    assert [c.args[0] for c in urlopen.call_args_list] == [
        f"https://github.com/dalance/svlint/releases/download/v0.9.5/{LINUX_ASSET}"
    ]
    assert (dest / "bin" / "svlint").exists()


def test_download_rejects_a_hash_mismatch(
    wrapper: ModuleType, mocker: MockerFixture, tmp_path: Path
) -> None:
    """A tampered or truncated archive stops the wrapper and leaves nothing behind."""
    _on(mocker, "Linux", "x86_64")
    _serve(wrapper, mocker, _release_zip())
    cache = tmp_path / "cache"
    with pytest.raises(SystemExit, match="sha256"):
        wrapper.download(cache / "install")
    assert list(cache.iterdir()) == []
