"""Download of the pinned sops release binary.

Only the SOPS options flow calls this, after the user confirmed the version,
source and size. Setup, polling and the binary lookup never download.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import secrets
import stat
from typing import BinaryIO

import aiohttp
from yarl import URL

from .const import SOPS_DOWNLOAD_FILENAME, SOPS_DOWNLOAD_VERSION
from .sops_manager import (
    SopsAsset,
    SopsError,
    _run_in_thread_to_completion,
    downloaded_sops_path,
    sops_download_asset,
)

_LOGGER = logging.getLogger(__name__)

# GitHub answers with one redirect to its asset host.
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_TIMEOUT = aiohttp.ClientTimeout(total=900, sock_connect=30, sock_read=60)
_CHUNK_SIZE = 1 << 20
# One download at a time, as each removes the partial files of earlier ones.
_DOWNLOAD_LOCK = asyncio.Lock()
_TEMP_PREFIX = ".sops-download-"
_TEMP_SUFFIX = ".tmp"
# Keeps the binary out of commits even where .storage is tracked.
_GITIGNORE = (
    "# git-ha-ppens: the downloaded sops binary is never committed\n"
    f"/{SOPS_DOWNLOAD_FILENAME}\n"
    f"/{_TEMP_PREFIX}*{_TEMP_SUFFIX}\n"
)


class SopsDownloadError(SopsError):
    """Raised when sops could not be downloaded; nothing was installed."""


class SopsDownloadUnsupportedError(SopsDownloadError):
    """Raised when no pinned sops release exists for this platform."""


class SopsChecksumMismatchError(SopsDownloadError):
    """Raised when the download does not match the pinned SHA-256."""


async def download_sops(session: aiohttp.ClientSession, storage_dir: Path) -> Path:
    """Download the pinned sops binary into storage_dir and return its path.

    The file is written to a temporary file next to its destination, checked
    against the pinned size and SHA-256, and only then made executable and
    renamed into place. Partial files of an earlier download are removed
    first. On any failure, including cancellation while downloading, the
    temporary file is removed and an existing copy stays as it was. A
    cancellation that arrives while the verified file is being installed waits
    for that step: if the rename already happened, the new copy stays.

    Raises:
        SopsDownloadUnsupportedError: No pinned release for this platform.
        SopsChecksumMismatchError: The download is not the pinned binary.
        SopsDownloadError: The download failed.
    """
    asset = sops_download_asset()
    if asset is None:
        raise SopsDownloadUnsupportedError(
            "No pinned sops release exists for this platform"
        )
    async with _DOWNLOAD_LOCK:
        return await _download(session, storage_dir, asset)


async def _download(
    session: aiohttp.ClientSession, storage_dir: Path, asset: SopsAsset
) -> Path:
    """Download and install asset; see download_sops()."""
    target = downloaded_sops_path(storage_dir)
    temp_path = storage_dir / f"{_TEMP_PREFIX}{secrets.token_hex(8)}{_TEMP_SUFFIX}"
    # Holds the open temporary file, so that a cancelled open still closes it.
    opened: list[BinaryIO] = []
    _LOGGER.info("Downloading sops %s from %s", SOPS_DOWNLOAD_VERSION, asset.url)
    try:
        await _run_in_thread_to_completion(
            lambda: opened.append(_open_temp_file(storage_dir, temp_path))
        )
        digest = await _fetch(session, asset, opened[0])
        if digest != asset.sha256:
            raise SopsChecksumMismatchError(
                f"The downloaded sops binary has SHA-256 {digest}, "
                f"expected {asset.sha256}"
            )
        await _run_in_thread_to_completion(
            lambda: _install(opened[0], temp_path, target)
        )
    except BaseException as err:
        await _run_in_thread_to_completion(lambda: _discard(opened, temp_path))
        if isinstance(err, OSError):
            raise SopsDownloadError(f"Could not store the sops binary: {err}") from err
        raise
    _LOGGER.info("Installed sops %s at %s", SOPS_DOWNLOAD_VERSION, target)
    return target


async def _fetch(
    session: aiohttp.ClientSession, asset: SopsAsset, temp_file: BinaryIO
) -> str:
    """Stream the asset into temp_file over HTTPS only; return its SHA-256."""
    url = URL(asset.url)
    for _ in range(_MAX_REDIRECTS + 1):
        if url.scheme != "https":
            raise SopsDownloadError(f"Refusing to download sops over {url.scheme}")
        try:
            async with session.get(
                url,
                allow_redirects=False,
                timeout=_TIMEOUT,
                # The pinned size and checksum are those of the raw file.
                headers={"Accept-Encoding": "identity"},
            ) as response:
                if response.status in _REDIRECT_STATUSES:
                    location = response.headers.get("Location")
                    if not location:
                        raise SopsDownloadError("Redirect without a location")
                    url = response.url.join(URL(location))
                    continue
                if response.status != 200:
                    raise SopsDownloadError(
                        f"Download failed with HTTP status {response.status}"
                    )
                return await _stream(response, asset.size, temp_file)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SopsDownloadError(f"Download failed: {err}") from err
    raise SopsDownloadError("Too many redirects")


async def _stream(
    response: aiohttp.ClientResponse, size: int, temp_file: BinaryIO
) -> str:
    """Write the response body, at most size bytes; return its SHA-256."""
    if response.content_length is not None and response.content_length != size:
        raise SopsDownloadError(
            f"The server announced {response.content_length} bytes, expected {size}"
        )
    digest = hashlib.sha256()
    received = 0
    async for chunk in response.content.iter_chunked(_CHUNK_SIZE):
        received += len(chunk)
        if received > size:
            raise SopsDownloadError(f"The download is larger than {size} bytes")
        digest.update(chunk)
        await _run_in_thread_to_completion(
            lambda chunk=chunk: temp_file.write(chunk)
        )
    if received != size:
        raise SopsDownloadError(f"Received {received} bytes, expected {size}")
    return digest.hexdigest()


def _open_temp_file(storage_dir: Path, temp_path: Path) -> BinaryIO:
    """Create the folder, its .gitignore and the private temporary file.

    Partial files left by an earlier download, for example after Home
    Assistant stopped during it, are removed first.
    """
    storage_dir.mkdir(parents=True, exist_ok=True)
    for stale in storage_dir.glob(f"{_TEMP_PREFIX}*{_TEMP_SUFFIX}"):
        stale.unlink(missing_ok=True)
    gitignore = storage_dir / ".gitignore"
    if (
        not gitignore.is_file()
        or gitignore.read_text(encoding="utf-8") != _GITIGNORE
    ):
        gitignore.write_text(_GITIGNORE, encoding="utf-8")
    fd = os.open(
        temp_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        stat.S_IRUSR | stat.S_IWUSR,
    )
    return os.fdopen(fd, "wb")


def _install(temp_file: BinaryIO, temp_path: Path, target: Path) -> None:
    """Make the verified temporary file executable and move it into place."""
    temp_file.flush()
    os.fsync(temp_file.fileno())
    temp_file.close()
    temp_path.chmod(stat.S_IRWXU)
    os.replace(temp_path, target)


def _discard(opened: list[BinaryIO], temp_path: Path) -> None:
    """Close and delete the temporary file, whatever state it is in."""
    for temp_file in opened:
        try:
            temp_file.close()
        except OSError as err:
            _LOGGER.debug("Could not close the partial sops download: %s", err)
    try:
        temp_path.unlink(missing_ok=True)
    except OSError as err:
        _LOGGER.warning(
            "Could not remove the partial sops download %s: %s", temp_path, err
        )
