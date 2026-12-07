"""SOPS (Secrets OPerationS) manager for git-ha-ppens.

Provides age key management, binary discovery, and transparent
encryption/decryption of Home Assistant secrets for GitOps workflows.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import posixpath
import re
import secrets
import shutil
import stat
import sys
import tempfile
from typing import Awaitable, Callable, Final, Mapping, NamedTuple, Sequence, TypeVar

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import yaml

from .const import (
    DEFAULT_SOPS_SECRETS_FILES,
    SOPS_DOWNLOAD_ASSETS,
    SOPS_DOWNLOAD_FILENAME,
    SOPS_DOWNLOAD_URL,
    SOPS_DOWNLOAD_VERSION,
    SOPS_ENC_EXTENSION,
)

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

# decrypt_file() without an expectation about the plaintext
_ANY_CONTENT: Final = object()


# BIP173 Bech32 character set
_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"

# HRP prefixes for age
AGE_SECRET_KEY_HRP: Final = "AGE-SECRET-KEY-"
AGE_RECIPIENT_HRP: Final = "age"

# A sops run holds the Git lock, so a hanging binary must not block every
# later commit, pull or push. Encrypting or decrypting a secrets file takes
# well under a second; the limit only catches a process that never returns.
SOPS_TIMEOUT_SECONDS: Final = 120

# SOPS quotes excerpts of the input it cannot parse, which may be plaintext.
_QUOTED_EXCERPT = re.compile(r"`[^`]*`|'[^']*'|\"[^\"]*\"")


class SopsError(Exception):
    """Base exception for all SOPS operations.

    ``files`` names the repository-relative secret files the error is
    about, when they are known.
    """

    def __init__(self, *args: object, files: Sequence[str] = ()) -> None:
        """Initialize the error with the secret files it is about."""
        super().__init__(*args)
        self.files = list(files)


class SopsBinaryNotFoundError(SopsError):
    """Raised when the SOPS executable cannot be found."""


class SopsConfigError(SopsError):
    """Raised when SOPS configuration or age keys are invalid."""


class SopsEncryptionError(SopsError):
    """Raised when file encryption fails."""


class SopsDecryptionError(SopsError):
    """Raised when file decryption fails or produces invalid YAML."""


class SopsConflictError(SopsError):
    """Raised when a secret and its sidecar changed independently."""


# --- X25519 & BIP 173 Bech32 for Age Keys ---


def _raw_public_key(raw_private_key: bytes) -> bytes:
    """Derive the 32-byte X25519 public key from a 32-byte private key."""
    private_key = X25519PrivateKey.from_private_bytes(raw_private_key)
    return private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _bech32_polymod(values: Sequence[int]) -> int:
    """Compute Bech32 polymod checksum."""
    generator = [0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3]
    chk = 1
    for value in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ value
        for i in range(5):
            chk ^= generator[i] if ((top >> i) & 1) else 0
    return chk


def _bech32_hrp_expand(hrp: str) -> list[int]:
    """Expand HRP string for Bech32 checksum calculation."""
    hrp_lower = hrp.lower()
    return (
        [ord(x) >> 5 for x in hrp_lower]
        + [0]
        + [ord(x) & 31 for x in hrp_lower]
    )


def _bech32_create_checksum(hrp: str, data: Sequence[int]) -> list[int]:
    """Compute Bech32 checksum bytes."""
    values = _bech32_hrp_expand(hrp) + list(data)
    polymod = _bech32_polymod(values + [0, 0, 0, 0, 0, 0]) ^ 1
    return [(polymod >> 5 * (5 - i)) & 31 for i in range(6)]


def _bech32_verify_checksum(hrp: str, data: Sequence[int]) -> bool:
    """Verify Bech32 checksum."""
    return _bech32_polymod(_bech32_hrp_expand(hrp) + list(data)) == 1


def _convertbits(
    data: bytes | Sequence[int],
    frombits: int,
    tobits: int,
    pad: bool = True,
) -> list[int] | None:
    """General power-of-2 base conversion."""
    acc = 0
    bits = 0
    ret: list[int] = []
    maxv = (1 << tobits) - 1
    max_acc = (1 << (frombits + tobits - 1)) - 1
    for value in data:
        if value < 0 or (value >> frombits):
            return None
        acc = ((acc << frombits) | value) & max_acc
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad and bits:
        ret.append((acc << (tobits - bits)) & maxv)
    elif not pad and (bits >= frombits or ((acc << (tobits - bits)) & maxv)):
        return None
    return ret


def _bech32_encode(hrp: str, data: Sequence[int]) -> str:
    """Encode HRP and 5-bit data as Bech32 string."""
    combined = list(data) + _bech32_create_checksum(hrp, data)
    return hrp + "1" + "".join([_BECH32_CHARSET[d] for d in combined])


def _bech32_decode(bech: str) -> tuple[str | None, list[int] | None]:
    """Validate and decode a Bech32 string.

    Per BIP 173, a Bech32 string must be entirely lowercase or entirely
    uppercase; mixed case is invalid (and ambiguous, since the checksum
    algorithm itself is case-insensitive) and must be rejected rather than
    silently accepted via case-folding.
    """
    bech = bech.strip()
    if bech != bech.lower() and bech != bech.upper():
        return (None, None)
    pos = bech.rfind("1")
    if pos < 1 or pos + 7 > len(bech):
        return (None, None)
    hrp = bech[:pos]
    data: list[int] = []
    for c in bech[pos + 1 :]:
        d = _BECH32_CHARSET.find(c.lower())
        if d == -1:
            return (None, None)
        data.append(d)
    if not _bech32_verify_checksum(hrp, data):
        return (None, None)
    return (hrp, data[:-6])


def validate_age_secret_key(secret_key: str) -> bool:
    """Validate whether an age secret key has valid HRP and checksum."""
    secret_key = secret_key.strip()
    if not secret_key.upper().startswith(f"{AGE_SECRET_KEY_HRP}1"):
        return False
    hrp, data = _bech32_decode(secret_key)
    if hrp is None or data is None or hrp.upper() != AGE_SECRET_KEY_HRP:
        return False
    raw = _convertbits(data, 5, 8, pad=False)
    return raw is not None and len(raw) == 32


def validate_age_recipient(recipient: str) -> bool:
    """Validate whether an age recipient has valid HRP and checksum."""
    recipient = recipient.strip()
    if not recipient.lower().startswith(f"{AGE_RECIPIENT_HRP}1"):
        return False
    hrp, data = _bech32_decode(recipient)
    if hrp is None or data is None or hrp.lower() != AGE_RECIPIENT_HRP:
        return False
    raw = _convertbits(data, 5, 8, pad=False)
    return raw is not None and len(raw) == 32


def generate_age_keypair() -> tuple[str, str]:
    """Generate a new age key pair; return (secret key, recipient)."""
    raw_private_key = X25519PrivateKey.generate().private_bytes_raw()
    secret_key = _bech32_encode(
        AGE_SECRET_KEY_HRP, _convertbits(raw_private_key, 8, 5, pad=True) or []
    ).upper()
    return secret_key, age_secret_to_recipient(secret_key)


def age_secret_to_recipient(secret_key: str) -> str:
    """Derive the public age recipient from an age secret key."""
    secret_key = secret_key.strip()
    if not validate_age_secret_key(secret_key):
        raise SopsConfigError("Invalid age secret key format or checksum")

    hrp, data = _bech32_decode(secret_key)
    if data is None:
        raise SopsConfigError("Could not decode secret key data")

    raw_priv_list = _convertbits(data, 5, 8, pad=False)
    if raw_priv_list is None or len(raw_priv_list) != 32:
        raise SopsConfigError("Decoded secret key is not exactly 32 bytes")

    raw_pub = _raw_public_key(bytes(raw_priv_list))

    pub_5bit = _convertbits(raw_pub, 8, 5, pad=True)
    if pub_5bit is None:
        raise SopsConfigError("Failed to convert public key bits")
    return _bech32_encode(AGE_RECIPIENT_HRP, pub_5bit).lower()


# --- SOPS Binary Discovery ---


def _is_executable_file(path: Path) -> bool:
    """Return whether path is a file the current user may execute."""
    return path.is_file() and os.access(path, os.X_OK)


class SopsAsset(NamedTuple):
    """The pinned sops release asset for this platform."""

    url: str
    sha256: str
    size: int


# Release asset architecture by platform.machine()
_SOPS_DOWNLOAD_ARCHES: Final = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
}


def sops_download_asset() -> SopsAsset | None:
    """Return the pinned sops asset for this host, or None if there is none."""
    if not sys.platform.startswith("linux"):
        return None
    arch = _SOPS_DOWNLOAD_ARCHES.get(platform.machine().lower())
    if arch is None:
        return None
    sha256, size = SOPS_DOWNLOAD_ASSETS[arch]
    url = SOPS_DOWNLOAD_URL.format(version=SOPS_DOWNLOAD_VERSION, arch=arch)
    return SopsAsset(url, sha256, size)


def downloaded_sops_path(storage_dir: Path) -> Path:
    """Return where the options flow stores the downloaded sops binary."""
    return storage_dir / SOPS_DOWNLOAD_FILENAME


# Per downloaded copy: the identity it was last checked with, and the result.
_download_identities: dict[Path, tuple[tuple[int, ...], bool]] = {}


def _download_problem(info: os.stat_result, asset: SopsAsset) -> str | None:
    """Return why a downloaded copy with these attributes is not used."""
    if not stat.S_ISREG(info.st_mode):
        return "it is not a regular file"
    if info.st_uid != os.getuid():
        return "it is owned by another user"
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "others can write to it"
    if info.st_size != asset.size:
        return f"it has {info.st_size} bytes, expected {asset.size}"
    return None


def _is_verified_download(path: Path) -> bool:
    """Return whether path is the pinned sops binary, written by this install.

    The copy must be a regular file, not a link, owned by this user, writable
    by nobody else, executable here, and have the pinned size and SHA-256. A
    copy from an older pinned version therefore no longer counts. The result
    is remembered for the file's identity (inode, size, mtime and ctime), so
    an unchanged copy is not hashed again and a rejected one is reported once;
    any change to the file checks it again.
    """
    asset = sops_download_asset()
    if asset is None:
        return False
    try:
        # Non-blocking, so that a FIFO at the path cannot hang the thread.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        _download_identities.pop(path, None)
        return False
    except OSError as err:
        return _remember_download_check(
            path, (-1, err.errno or 0), f"it cannot be opened: {err}"
        )
    identity: tuple[int, ...] | None = None
    try:
        info = os.fstat(fd)
        identity = (
            info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        )
        known = _download_identities.get(path)
        if known is not None and known[0] == identity:
            return known[1]
        problem = _download_problem(info, asset)
        if problem is None and not os.access(path, os.X_OK):
            problem = "it cannot be executed here, for example on a noexec mount"
        if problem is None:
            problem = _hash_problem(fd, asset)
    except OSError as err:
        return _remember_download_check(path, identity, f"it cannot be read: {err}")
    finally:
        os.close(fd)
    return _remember_download_check(path, identity, problem)


def _hash_problem(fd: int, asset: SopsAsset) -> str | None:
    """Return why the open regular file fd does not hold the pinned binary."""
    digest = hashlib.sha256()
    while block := os.read(fd, 1 << 20):
        digest.update(block)
    if digest.hexdigest() != asset.sha256:
        return "it does not match the pinned SHA-256"
    return None


def _remember_download_check(
    path: Path, identity: tuple[int, ...] | None, problem: str | None
) -> bool:
    """Store a check result; log a problem once per identity. Return ok."""
    known = _download_identities.get(path)
    if identity is not None:
        _download_identities[path] = (identity, problem is None)
    if problem is None:
        return True
    if identity is None or known is None or known[0] != identity:
        _LOGGER.warning("Not using the downloaded sops at %s: %s", path, problem)
    return False


def verified_downloaded_sops(storage_dir: Path) -> Path | None:
    """Return the downloaded sops binary if the lookup would use it."""
    downloaded = downloaded_sops_path(storage_dir)
    return downloaded if _is_verified_download(downloaded) else None


def find_sops_binary(custom_path: str = "", storage_dir: Path | None = None) -> Path:
    """Locate the SOPS executable; never downloads it.

    Args:
        custom_path: User-configured path to the sops executable. When set,
            nothing else is searched.
        storage_dir: The integration's .storage folder. When given and sops is
            not on PATH, a copy the options flow downloaded there is used if
            it still passes verification.

    Raises:
        SopsBinaryNotFoundError: If no executable is found.
    """
    if custom_path:
        custom_exec = Path(custom_path)
        if custom_exec.is_file() and os.access(custom_exec, os.X_OK):
            return custom_exec
        raise SopsBinaryNotFoundError(
            f"Configured SOPS binary at '{custom_path}' does not exist or is not executable."
        )

    which_sops = shutil.which("sops")
    if which_sops:
        return Path(which_sops)

    if storage_dir is not None:
        downloaded = verified_downloaded_sops(storage_dir)
        if downloaded is not None:
            return downloaded

    raise SopsBinaryNotFoundError(
        "SOPS executable not found on PATH. Install SOPS or configure the path to its binary."
    )


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a repo-relative glob into a case-insensitive regex.

    ``*``/``?`` never cross a path separator, ``**/`` matches zero or more
    directories and ``**`` matches anything, mirroring ``Path.glob``. Used to
    match path strings against the configured patterns without touching the
    file system.
    """
    pat = pattern.lstrip("/")
    out: list[str] = []
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        elif pat[i] == "[" and (end := pat.find("]", i + 2)) != -1:
            body = pat[i + 1 : end]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append(f"[{body}]")
            i = end + 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.IGNORECASE)


# Variables that let sops find age identities other than the configured key
_AMBIENT_AGE_KEY_VARIABLES: Final = (
    "SOPS_AGE_KEY_FILE",
    "SOPS_AGE_KEY_CMD",
    "SOPS_AGE_SSH_PRIVATE_KEY_FILE",
    "SOPS_AGE_SSH_PRIVATE_KEY_CMD",
)


class _SecretLoader(yaml.SafeLoader):
    """SafeLoader that keeps custom tags such as !include as part of a value."""


def _construct_tagged(
    loader: _SecretLoader, tag: str, node: yaml.Node
) -> tuple[str, object]:
    if isinstance(node, yaml.MappingNode):
        return tag, loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return tag, loader.construct_sequence(node, deep=True)
    return tag, loader.construct_scalar(node)


_SecretLoader.add_multi_constructor("!", _construct_tagged)


def _typed(value: object) -> object:
    """Return a form of parsed data in which equality also compares types."""
    if isinstance(value, dict):
        return {_typed(key): _typed(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return tuple(_typed(item) for item in value)
    return type(value).__name__, repr(value)


def _parse_secret(content: bytes, content_type: str) -> object:
    """Parse a YAML or JSON secret for comparison.

    Raises:
        SopsEncryptionError: If it cannot be parsed. The parser's own message
            is dropped because it quotes the content.
    """
    try:
        if content_type == "json":
            return _typed(json.loads(content))
        # A subclass of SafeLoader: no arbitrary objects are constructed.
        return _typed(yaml.load(content, Loader=_SecretLoader))
    except (yaml.YAMLError, ValueError, TypeError) as err:
        raise SopsEncryptionError("the file could not be parsed") from err


def _same_secret(first: bytes, second: bytes, content_type: str) -> bool:
    """Return whether two plaintexts hold the same secret data.

    SOPS writes YAML and JSON back in its own formatting, so a plaintext
    written by hand rarely equals what decrypting returns byte for byte.
    Comparing the parsed data, as _verify_new_sidecar() does, keeps an
    unchanged secret from being encrypted again. Other content types and
    anything that cannot be parsed are compared byte for byte.
    """
    if first == second:
        return True
    if content_type not in ("yaml", "json"):
        return False
    try:
        return _parse_secret(first, content_type) == _parse_secret(
            second, content_type
        )
    except SopsEncryptionError:
        return False


def _readable_entry(sidecar: bytes, envelope_type: str) -> str | None:
    """Return what a sidecar leaves unencrypted, or None if nothing.

    SOPS keeps empty strings and nulls as they are; they hold no secret.
    Only key names are returned, never values.
    """
    if envelope_type == "json":
        document = json.loads(sidecar)
    else:
        for line in sidecar.decode("utf-8").splitlines():
            if line.startswith("sops:"):
                break
            comment = line.strip()
            if comment.startswith("#") and not comment.startswith(("#ENC[", "# ENC[")):
                if comment != "#":
                    return "a comment"
        document = yaml.safe_load(sidecar)

    def _search(value: object, path: str) -> str | None:
        if isinstance(value, dict):
            items = value.items()
        elif isinstance(value, list):
            items = enumerate(value)
        elif value is None or (
            isinstance(value, str) and (value == "" or value.startswith("ENC["))
        ):
            return None
        else:
            return path or "the content"
        for key, item in items:
            found = _search(item, f"{path}.{key}" if path else str(key))
            if found is not None:
                return found
        return None

    if isinstance(document, dict):
        document = {key: value for key, value in document.items() if key != "sops"}
    return _search(document, "")


def _git_blob_id(content: bytes, object_format: str = "sha1") -> str:
    """Return the object ID Git gives a file with this content.

    ``object_format`` is the repository's hash algorithm, "sha1" or "sha256".
    """
    data = b"blob %d\0" % len(content) + content
    if object_format == "sha256":
        return hashlib.sha256(data).hexdigest()
    return hashlib.sha1(data, usedforsecurity=False).hexdigest()


def _read_if_file(path: Path) -> bytes | None:
    """Return a file's content, or None if it is not a regular file."""
    return path.read_bytes() if path.is_file() else None


def _remove_temp_file(path: Path) -> None:
    """Delete a temporary file if it exists, ignoring failures."""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


async def _run_in_thread_to_completion(func: Callable[[], _T]) -> _T:
    """Run ``func`` in a worker thread and wait for it even if cancelled.

    A write must be finished before a caller's rollback or the next holder
    of a lock looks at the file, as it was when it ran on the event loop. A
    cancellation that arrives meanwhile is raised once ``func`` has
    returned; an error ``func`` raises wins.
    """
    future = asyncio.ensure_future(asyncio.to_thread(func))
    cancelled: asyncio.CancelledError | None = None
    while not future.done():
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError as err:
            cancelled = err
    result = future.result()
    if cancelled is not None:
        raise cancelled
    return result


class SidecarCheck(NamedTuple):
    """What the configured sidecars hold for a key, by plain path."""

    # Every configured secret that has a sidecar
    sidecars: list[str]
    # The key cannot decrypt the sidecar
    undecryptable: list[str]
    # The plaintext exists and differs from what the sidecar holds
    differing: list[str]
    # Hashes of each differing plaintext and sidecar, to notice later changes
    differing_digests: list[tuple[str, str]]


# --- SOPS Manager Class ---


class SopsManager:
    """Manages encryption and decryption of secrets using SOPS and age."""

    def __init__(
        self,
        repo_path: str | Path,
        age_key: str = "",
        age_recipient: str = "",
        custom_binary_path: str = "",
        storage_dir: Path | None = None,
        secrets_files: Sequence[str] | None = None,
    ) -> None:
        """Initialize the SOPS manager."""
        self._repo_path = Path(repo_path)
        self._age_key = age_key.strip()
        self._age_recipient = age_recipient.strip()
        self._custom_binary_path = custom_binary_path.strip()
        self._storage_dir = storage_dir or (self._repo_path / ".storage" / "git_ha_ppens")
        self._cached_binary_path: Path | None = None
        self._secrets_files: list[str] = [
            f.strip()
            for f in (secrets_files or DEFAULT_SOPS_SECRETS_FILES)
            if f.strip() and not f.strip().startswith("#")
        ]

        # Per plain secret: the SHA-256 of the plaintext and of its sidecar
        # when one was last written from or decrypted to the other.
        self._hashes: dict[str, dict[str, str | None]] = self._load_hashes()
        # Set by GitManager: whether HEAD's history holds a blob at a path,
        # given its object ID per hash algorithm ("sha1", "sha256")
        self.is_committed: (
            Callable[[str, Mapping[str, str | None]], Awaitable[bool]] | None
        ) = None
        # Keeps encryption from running with the old recipient during a rotation
        self._encryption_lock = asyncio.Lock()

        # If recipient is missing but secret key is present, auto-derive recipient
        if not self._age_recipient and self._age_key:
            try:
                self._age_recipient = age_secret_to_recipient(self._age_key)
            except SopsConfigError as err:
                _LOGGER.warning("Could not derive age recipient from secret key: %s", err)

    async def get_binary_path(self) -> Path:
        """Get or discover the SOPS binary path."""
        cached = self._cached_binary_path
        if cached is not None:
            # A downloaded copy is verified again whenever it changed.
            check = (
                _is_verified_download
                if cached == downloaded_sops_path(self._storage_dir)
                else _is_executable_file
            )
            if await asyncio.to_thread(check, cached):
                return cached

        self._cached_binary_path = await asyncio.to_thread(
            find_sops_binary, self._custom_binary_path, self._storage_dir
        )
        return self._cached_binary_path

    async def is_ready(self) -> bool:
        """Return whether a SOPS binary is found and a key and recipient are set."""
        if not self._age_key or not self._age_recipient:
            return False
        try:
            await self.get_binary_path()
        except SopsBinaryNotFoundError:
            return False
        return True

    def _redact_output(self, text: str) -> str:
        """Redact sensitive keys from command output or errors."""
        redacted = text
        if self._age_key:
            redacted = redacted.replace(self._age_key, "[REDACTED_AGE_KEY]")
        redacted = re.sub(
            r"AGE-SECRET-KEY-1[0-9A-Z]{58}",
            "[REDACTED_AGE_KEY]",
            redacted,
            flags=re.IGNORECASE,
        )
        return redacted

    async def _exec_sops(
        self,
        bin_path: Path,
        *args: str,
        age_key: str | None = None,
    ) -> bytes:
        """Execute SOPS binary with sanitized environment; return raw stdout bytes.

        Shared by ``_run_sops_cmd`` (text output) and ``_run_sops_cmd_bytes``
        (raw binary output, used for non-YAML/JSON secrets) so both go
        through identical process handling and error reporting.
        """
        cmd = [str(bin_path), *args]
        # sops also reads keys.txt from the user's configuration directory and
        # SSH keys from ~/.ssh, which would let another key decrypt. Each run
        # gets a new empty home, so nothing can be placed there beforehand.
        try:
            home_dir = await asyncio.to_thread(
                tempfile.TemporaryDirectory, prefix="git_ha_ppens_sops_home_"
            )
        except OSError as err:
            raise SopsError(
                f"Failed to create an empty home directory for SOPS: {err}"
            ) from err
        home = home_dir.name
        env = {
            **{
                name: value
                for name, value in os.environ.items()
                if name not in _AMBIENT_AGE_KEY_VARIABLES
            },
            "LC_ALL": "C",
            "HOME": home,
            "XDG_CONFIG_HOME": home,
        }
        # age_key replaces the configured key for a single run, such as the
        # throwaway key of find_unencryptable_secret().
        key = self._age_key if age_key is None else age_key
        if key:
            env["SOPS_AGE_KEY"] = key

        process: asyncio.subprocess.Process | None = None
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._repo_path),
                env=env,
            )
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    process.communicate(), SOPS_TIMEOUT_SECONDS
                )
            except TimeoutError as err:
                raise SopsError(
                    f"SOPS did not finish within {SOPS_TIMEOUT_SECONDS} seconds "
                    "and was stopped"
                ) from err
        except OSError as err:
            raise SopsError(f"Failed to execute SOPS binary: {err}") from err
        finally:
            # A timed out or cancelled run must not keep running in the
            # background, holding the decrypted secret in its output pipe.
            if process is not None and process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await asyncio.shield(process.wait())
            await asyncio.to_thread(home_dir.cleanup)

        if process.returncode != 0:
            # stdout may be decrypted content and is never reported.
            stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
            err_msg = (
                self._redact_output(_QUOTED_EXCERPT.sub("[REDACTED]", stderr))
                if stderr
                else f"exit code {process.returncode}"
            )
            raise SopsError(f"SOPS command failed: {err_msg}")

        return stdout_bytes

    async def _run_sops_cmd(
        self,
        bin_path: Path,
        *args: str,
    ) -> str:
        """Execute SOPS binary and return stdout decoded as UTF-8 text."""
        stdout_bytes = await self._exec_sops(bin_path, *args)
        return stdout_bytes.decode("utf-8", errors="replace")

    async def _run_sops_cmd_bytes(
        self,
        bin_path: Path,
        *args: str,
    ) -> bytes:
        """Execute SOPS binary and return raw stdout bytes, undecoded.

        Used for non-YAML/JSON secrets (``--output-type binary``) so
        arbitrary bytes round-trip exactly instead of being mangled by a
        UTF-8 decode/re-encode cycle.
        """
        return await self._exec_sops(bin_path, *args)

    async def ensure_sops_config(self) -> bool:
        """Ensure .sops.yaml configuration exists in repository root.

        Creates .sops.yaml if it does not exist.
        If it exists and the recipient is not referenced in the existing file,
        it appends the recipient without destroying existing multi-recipient rules.
        """
        return await asyncio.to_thread(self._ensure_sops_config_sync)

    def _ensure_sops_config_sync(self) -> bool:
        """Do the work of ensure_sops_config(); runs in a worker thread."""
        config_path = self._repo_path / ".sops.yaml"
        recipient = self._age_recipient
        if not recipient:
            return False

        # Read existing file to check whether recipient is already present
        if config_path.is_file():
            existing = config_path.read_text(encoding="utf-8")
            if recipient in existing:
                return False  # Already correctly configured

            # Try to safely parse and append recipient without destroying existing configuration
            try:
                parsed = yaml.safe_load(existing)
            except yaml.YAMLError as err:
                _LOGGER.warning(
                    "Could not append recipient to existing .sops.yaml because it is "
                    "not valid YAML; leaving it untouched: %s", err,
                )
                return False

            if (
                isinstance(parsed, dict)
                and "creation_rules" in parsed
                and isinstance(parsed["creation_rules"], list)
                and parsed["creation_rules"]
                and isinstance(parsed["creation_rules"][0], dict)
            ):
                first_rule = parsed["creation_rules"][0]
                existing_age = first_rule.get("age", "")
                if isinstance(existing_age, str) and existing_age.strip():
                    first_rule["age"] = f"{existing_age.strip()},{recipient}"
                elif isinstance(existing_age, list):
                    first_rule["age"].append(recipient)
                else:
                    first_rule["age"] = recipient

                updated = yaml.safe_dump(parsed, sort_keys=False)
                config_path.write_text(updated, encoding="utf-8")
                _LOGGER.info(
                    "Appended age recipient %s to existing .sops.yaml",
                    recipient,
                )
                return True

            # The existing file doesn't match the shape we know how to safely
            # merge into (e.g. no creation_rules, or an unexpected first
            # entry). Leave it untouched rather than falling through to the
            # "create a new file" branch below, which would silently
            # overwrite -- and discard -- whatever the user has configured
            # there (other creation_rules entries, comments, path_regex
            # scoping, etc.).
            _LOGGER.warning(
                "Existing .sops.yaml at %s does not have a recognizable "
                "creation_rules structure; leaving it untouched. Add recipient "
                "%s to it manually, or encryption will fail with 'no matching "
                "creation rules'.",
                config_path,
                recipient,
            )
            return False

        content = (
            "# git-ha-ppens: Auto-generated SOPS configuration for Home Assistant\n"
            "creation_rules:\n"
            "  - path_regex: .*\n"
            f"    age: >-\n      {recipient}\n"
        )
        config_path.write_text(content, encoding="utf-8")
        _LOGGER.info(
            "Wrote .sops.yaml for age recipient %s", recipient
        )
        return True

    async def replace_unusable_key(
        self, new_key: str, new_recipient: str
    ) -> list[str]:
        """Switch to a key that already decrypts every sidecar.

        For a current key that cannot decrypt all of them and so cannot rotate
        them. Its recipient is still removed from .sops.yaml and from every
        sidecar that lists it, using the new key.

        Returns the rotated sidecar paths.

        Raises:
            SopsConfigError: If .sops.yaml or a sidecar do not allow it.
            SopsError: If SOPS or writing fails.
        """
        return await self._rotate(new_key, new_recipient, old_key_unusable=True)

    async def rotate_recipient(self, new_key: str, new_recipient: str) -> list[str]:
        """Replace the instance's age key and revoke the old recipient.

        The recipient of the current key is replaced in every creation rule of
        .sops.yaml and in every sidecar of the configured secrets. Each sidecar
        is rotated by SOPS from its own content: plaintext files are neither
        read nor written, so pending plaintext edits stay pending. The
        instance switches to the new
        key only after every sidecar was verified. On failure .sops.yaml and
        the sidecars are restored.

        Returns the rotated sidecar paths.

        Raises:
            SopsConfigError: If the new credentials, .sops.yaml or a sidecar
                do not allow a complete rotation.
            SopsError: If SOPS or writing fails.
        """
        return await self._rotate(new_key, new_recipient, old_key_unusable=False)

    async def _rotate(
        self, new_key: str, new_recipient: str, *, old_key_unusable: bool
    ) -> list[str]:
        """Do the work of rotate_recipient() and replace_unusable_key()."""
        new_key = new_key.strip()
        new_recipient = new_recipient.strip()
        async with self._encryption_lock:
            if age_secret_to_recipient(new_key) != new_recipient:
                raise SopsConfigError("The new age recipient does not match the new key.")
            if not self._age_key:
                raise SopsConfigError("Cannot rotate: no current age key is configured.")
            old_recipient = age_secret_to_recipient(self._age_key)
            if old_recipient == new_recipient:
                raise SopsConfigError("The new age key is the same as the current one.")

            pairs, linked = await asyncio.to_thread(
                self._find_sidecars, self._secrets_files
            )
            if linked:
                raise SopsConfigError(
                    "Cannot rotate: these encrypted files are reached through a "
                    f"symlink: {', '.join(linked)}"
                )
            sidecars = sorted(pairs)
            if old_key_unusable:
                # Only these list the old recipient; the new key opens them.
                sidecars = await asyncio.to_thread(
                    lambda: [
                        rel
                        for rel in sidecars
                        if old_recipient.encode()
                        in (self._repo_path / rel).read_bytes()
                    ]
                )

            config_path = self._repo_path / ".sops.yaml"
            new_config, originals = await asyncio.to_thread(
                self._prepare_rotation, sidecars, old_recipient, new_recipient
            )
            old_credentials = self._age_key, self._age_recipient
            if old_key_unusable:
                self._age_key = new_key
            try:
                if new_config is not None:
                    await _run_in_thread_to_completion(
                        lambda: self._write_with_mode(
                            config_path,
                            new_config.encode("utf-8"),
                            originals[".sops.yaml"][1].st_mode,
                        )
                    )
                for enc_rel in sidecars:
                    await self._rotate_sidecar(
                        enc_rel, old_recipient, new_recipient, originals[enc_rel]
                    )
                    await asyncio.to_thread(
                        self._check_sidecar_recipients,
                        enc_rel,
                        old_recipient,
                        new_recipient,
                    )
            except BaseException as err:
                self._age_key, self._age_recipient = old_credentials
                await _run_in_thread_to_completion(
                    functools.partial(self._undo_rotation, originals, err)
                )
                if isinstance(err, OSError):
                    raise SopsError(f"Key rotation failed: {err}") from err
                raise

            self._age_key = new_key
            self._age_recipient = new_recipient
            for enc_rel, plain_rel in pairs.items():
                if enc_rel not in originals:
                    continue
                entry = self._hashes.get(plain_rel)
                old_hash = hashlib.sha256(originals[enc_rel][0]).hexdigest()
                if entry is not None and entry["sidecar"] == old_hash:
                    new_sidecar = await asyncio.to_thread(
                        (self._repo_path / enc_rel).read_bytes
                    )
                    entry["sidecar"] = hashlib.sha256(new_sidecar).hexdigest()
                    entry["blob"] = _git_blob_id(new_sidecar)
                    entry["blob_sha256"] = _git_blob_id(new_sidecar, "sha256")
            await self._save_hashes()
            _LOGGER.info("Rotated the age key of: %s", sidecars)
            return sidecars

    def _prepare_rotation(
        self, sidecars: Sequence[str], old_recipient: str, new_recipient: str
    ) -> tuple[str | None, dict[str, tuple[bytes, os.stat_result]]]:
        """Return the rotated .sops.yaml content and a snapshot to undo with.

        Raises:
            SopsConfigError: If .sops.yaml does not allow a rotation.
            SopsError: If a file cannot be read.
        """
        config_path = self._repo_path / ".sops.yaml"
        if config_path.is_symlink():
            raise SopsConfigError("Cannot rotate: .sops.yaml is a symlink.")
        new_config: str | None = None
        if config_path.is_file():
            new_config = self._replace_config_recipient(
                config_path.read_text(encoding="utf-8"),
                old_recipient,
                new_recipient,
            )
        elif sidecars:
            raise SopsConfigError("Cannot rotate: .sops.yaml is missing.")

        originals = self._snapshot_files(
            [*sidecars, *([".sops.yaml"] if config_path.is_file() else [])]
        )
        return new_config, originals

    async def _rotate_sidecar(
        self,
        enc_relative_path: str,
        old_recipient: str,
        new_recipient: str,
        original: tuple[bytes, os.stat_result],
    ) -> None:
        """Let SOPS swap the recipients and data key of one sidecar.

        The sidecar is replaced atomically and keeps its format and
        permissions.

        Raises:
            SopsError: If SOPS fails.
            OSError: If the sidecar cannot be replaced.
        """
        content, info = original
        enc_file = self._repo_path / enc_relative_path
        is_json = await asyncio.to_thread(self._is_json_envelope, enc_relative_path)
        file_format = "json" if is_json else "yaml"
        temp_file = await asyncio.to_thread(self._temp_path, enc_file.name)

        args = ["--rotate"]
        # SOPS would list an already present recipient twice
        if new_recipient.encode() not in content:
            args.extend(["--add-age", new_recipient])
        args.extend(
            [
                "--rm-age", old_recipient,
                "--input-type", file_format,
                "--output-type", file_format,
                "--output", str(temp_file),
                str(enc_file),
            ]
        )

        def _install_sidecar() -> None:
            temp_file.chmod(stat.S_IMODE(info.st_mode))
            temp_file.replace(enc_file)

        bin_path = await self.get_binary_path()
        try:
            await self._run_sops_cmd(bin_path, *args)
            await _run_in_thread_to_completion(_install_sidecar)
        finally:
            await asyncio.to_thread(_remove_temp_file, temp_file)

    @staticmethod
    def _replace_config_recipient(
        content: str, old_recipient: str, new_recipient: str
    ) -> str | None:
        """Return .sops.yaml content with the old recipient replaced.

        Returns None if no creation rule lists the old recipient.

        Raises:
            SopsConfigError: If the structure is not recognised or the old
                recipient would remain.
        """
        try:
            parsed = yaml.safe_load(content)
        except yaml.YAMLError as err:
            raise SopsConfigError(f"Cannot rotate: .sops.yaml is not valid YAML: {err}") from err

        rules = parsed.get("creation_rules") if isinstance(parsed, dict) else None
        if not (
            isinstance(rules, list)
            and rules
            and all(isinstance(rule, dict) for rule in rules)
        ):
            raise SopsConfigError("Cannot rotate: .sops.yaml has no recognisable creation_rules.")

        updated_rules: list[dict] = []
        for rule in rules:
            age = rule.get("age")
            if isinstance(age, str):
                entries = [entry.strip() for entry in age.split(",") if entry.strip()]
            elif age is None:
                entries = []
            elif isinstance(age, list) and all(isinstance(entry, str) for entry in age):
                entries = [entry.strip() for entry in age]
            else:
                raise SopsConfigError("Cannot rotate: unrecognised 'age' value in .sops.yaml.")

            if old_recipient in entries:
                replaced = list(
                    dict.fromkeys(
                        new_recipient if entry == old_recipient else entry
                        for entry in entries
                    )
                )
                rule = {**rule, "age": ",".join(replaced) if isinstance(age, str) else replaced}
            updated_rules.append(rule)

        updated = yaml.safe_dump({**parsed, "creation_rules": updated_rules}, sort_keys=False)
        if old_recipient in updated:
            raise SopsConfigError(
                "Cannot rotate: .sops.yaml lists the old recipient outside the "
                "'age' entries of its creation rules. Replace it manually."
            )
        return updated if updated_rules != rules else None

    def _check_sidecar_recipients(
        self, enc_relative_path: str, old_recipient: str, new_recipient: str
    ) -> None:
        """Verify a sidecar names the new and no longer the old recipient.

        Raises:
            SopsConfigError: If the recipients are not as expected.
        """
        text = (self._repo_path / enc_relative_path).read_text(encoding="utf-8")
        if old_recipient in text or new_recipient not in text:
            raise SopsConfigError(
                f"'{enc_relative_path}' was not rotated to the new recipient."
            )

    def _snapshot_files(
        self, relative_paths: Sequence[str]
    ) -> dict[str, tuple[bytes, os.stat_result]]:
        """Read the content and metadata of files that a rotation will change."""
        snapshot: dict[str, tuple[bytes, os.stat_result]] = {}
        for rel in relative_paths:
            path = self._repo_path / rel
            try:
                snapshot[rel] = (path.read_bytes(), path.stat())
            except OSError as err:
                raise SopsError(f"Could not read '{rel}': {err}") from err
        return snapshot

    def _write_with_mode(self, target: Path, content: bytes, mode: int) -> None:
        """Atomically replace ``target`` and give it the permissions of ``mode``."""
        self._replace_with_private_file(target, content)
        target.chmod(stat.S_IMODE(mode))

    def _undo_rotation(
        self,
        originals: Mapping[str, tuple[bytes, os.stat_result]],
        cause: BaseException,
    ) -> None:
        """Put .sops.yaml and the sidecars back as they were before a rotation.

        Raises:
            SopsError: After all files were tried, naming every file that
                could not be restored.
        """
        failures: list[str] = []
        for rel, (content, info) in originals.items():
            path = self._repo_path / rel
            try:
                if path.is_file() and path.read_bytes() == content:
                    continue
                self._write_with_mode(path, content, info.st_mode)
            except (OSError, SopsError) as err:
                failures.append(f"'{rel}' ({err})")

        if failures:
            message = (
                f"Key rotation failed ({self._redact_output(str(cause))}) and these "
                f"files could not be restored: {'; '.join(failures)}"
            )
            _LOGGER.error(message)
            raise SopsError(message) from cause

    def _hash_cache_path(self) -> Path:
        """Return this repository's hash cache file.

        Entries are keyed by repository-relative path, so every repository
        needs its own file even when several share one storage directory.
        """
        repo_id = hashlib.sha256(
            str(self._repo_path.resolve()).encode("utf-8")
        ).hexdigest()[:16]
        return self._storage_dir / f"git_ha_ppens_sops_hashes_{repo_id}.json"

    def _load_hashes(self) -> dict[str, dict[str, str | None]]:
        """Read the hash cache; a missing or invalid file yields an empty one."""
        try:
            data = json.loads(self._hash_cache_path().read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            _LOGGER.debug("No usable SOPS hash cache: %s", err)
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            rel: {
                "plain": entry["plain"],
                "sidecar": entry.get("sidecar"),
                "blob": entry.get("blob"),
                "blob_sha256": entry.get("blob_sha256"),
            }
            for rel, entry in data.items()
            if isinstance(entry, dict)
            and isinstance(entry.get("plain"), str)
            and isinstance(entry.get("sidecar"), (str, type(None)))
        }

    async def _record_hashes(
        self, plain_relative_path: str, plain: bytes, sidecar: bytes | None
    ) -> None:
        """Remember that a plaintext and its sidecar hold the same secret.

        This is the base that tells which side changed later. Without it the
        plaintext counts as the current one.
        """
        self._hashes[plain_relative_path] = {
            "plain": hashlib.sha256(plain).hexdigest(),
            "sidecar": hashlib.sha256(sidecar).hexdigest() if sidecar is not None else None,
            # Git's object ID for the sidecar, for SHA-1 and SHA-256
            # repositories; GitManager picks the one its repository uses.
            "blob": _git_blob_id(sidecar) if sidecar is not None else None,
            "blob_sha256": (
                _git_blob_id(sidecar, "sha256") if sidecar is not None else None
            ),
        }
        await self._save_hashes()

    async def _save_hashes(self) -> None:
        """Write the hash cache; a failure is logged and otherwise ignored."""
        content = json.dumps(self._hashes)

        def _write() -> None:
            cache_path = self._hash_cache_path()
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(content, encoding="utf-8")

        try:
            await asyncio.to_thread(_write)
        except OSError as err:
            _LOGGER.warning("Could not save the SOPS hash cache: %s", err)

    async def ensure_sops_gitignore(self) -> bool:
        """Ensure that encrypted secret files are never ignored by .gitignore."""
        return await asyncio.to_thread(self._ensure_sops_gitignore_sync)

    def _ensure_sops_gitignore_sync(self) -> bool:
        """Do the work of ensure_sops_gitignore(); runs in a worker thread."""
        gitignore_path = self._repo_path / ".gitignore"
        if not gitignore_path.is_file():
            return False

        try:
            content = gitignore_path.read_text(encoding="utf-8")
        except OSError:
            return False

        patterns = ["!*.enc.yaml", "!*.enc.yml", "!*.enc.json"]
        lines = [line.strip() for line in content.splitlines()]
        missing = [p for p in patterns if p not in lines]
        if not missing:
            return False

        if content and not content.endswith("\n"):
            content += "\n"
        content += "\n# Allow SOPS encrypted secrets files\n"
        content += "\n".join(missing) + "\n"
        gitignore_path.write_text(content, encoding="utf-8")
        _LOGGER.info("Appended SOPS unignore patterns to .gitignore: %s", missing)
        return True

    @staticmethod
    def _sops_content_type(relative_path: str) -> str:
        """Classify a plain secret's content as a SOPS ``--input``/``--output-type``.

        SOPS structurally parses YAML/JSON so it can encrypt individual
        values, and treats everything else as an opaque blob ("binary"
        store). Passing this explicitly (instead of letting SOPS guess from
        a file extension it may not recognise, such as .txt or .pem) is what
        makes encrypt_file()/decrypt_file() round-trip exactly for
        non-YAML/JSON secrets.
        """
        ext = Path(relative_path).name.lower()
        if ext.endswith((".yaml", ".yml")):
            return "yaml"
        if ext.endswith(".json"):
            return "json"
        return "binary"

    @staticmethod
    def _sops_envelope_type(enc_relative_path: str) -> str:
        """Return the SOPS file format of an encrypted sidecar's own envelope.

        This is always yaml or json (get_encrypted_relative_path never
        produces another extension), independent of what content type the
        wrapped plaintext has.
        """
        return "json" if enc_relative_path.lower().endswith(".json") else "yaml"

    @staticmethod
    def get_encrypted_relative_path(plain_relative_path: str) -> str:
        """Convert a plain secrets filename to its encrypted counterpart.

        Idempotent: a path that is already an encrypted sidecar name is
        returned unchanged.

        Example:
            'secrets.yaml' -> 'secrets.enc.yaml'
            'esphome/secrets.yaml' -> 'esphome/secrets.enc.yaml'
            'SERVICE_ACCOUNT.json' -> 'SERVICE_ACCOUNT.enc.json'
            'secrets.enc.yaml' -> 'secrets.enc.yaml'
        """
        p = Path(plain_relative_path)
        name = p.name
        name_lower = name.lower()
        if name_lower.endswith((".enc.yaml", ".enc.yml", ".enc.json")) or name_lower.endswith(
            SOPS_ENC_EXTENSION
        ):
            return plain_relative_path
        if name.endswith(".yaml"):
            new_name = name[:-5] + ".enc.yaml"
        elif name.endswith(".yml"):
            new_name = name[:-4] + ".enc.yml"
        elif name.endswith(".json"):
            new_name = name[:-5] + ".enc.json"
        else:
            new_name = name + SOPS_ENC_EXTENSION
        return str(p.parent / new_name) if str(p.parent) != "." else new_name

    @staticmethod
    def get_plain_relative_path(enc_relative_path: str) -> str:
        """Convert an encrypted relative path to its plain counterpart.

        Example:
            'secrets.enc.yaml' -> 'secrets.yaml'
            'esphome/secrets.enc.yaml' -> 'esphome/secrets.yaml'
            'SERVICE_ACCOUNT.enc.json' -> 'SERVICE_ACCOUNT.json'
            'SERVICE_ACCOUNT.json.enc.yaml' -> 'SERVICE_ACCOUNT.json'
        """
        p = Path(enc_relative_path)
        name = p.name
        for ext in (".json", ".txt", ".conf", ".cfg", ".ini", ".env", ".yaml", ".yml"):
            if name.endswith(f"{ext}.enc.yaml"):
                new_name = name[:-9]
                return str(p.parent / new_name) if str(p.parent) != "." else new_name
        if name.endswith(".enc.json"):
            new_name = name[:-9] + ".json"
        elif name.endswith(".enc.yaml"):
            new_name = name[:-9] + ".yaml"
        elif name.endswith(".enc.yml"):
            new_name = name[:-8] + ".yml"
        elif ".enc." in name:
            new_name = name.replace(".enc.", ".")
        elif name.endswith(SOPS_ENC_EXTENSION):
            new_name = name[:-len(SOPS_ENC_EXTENSION)]
        else:
            new_name = name
        return str(p.parent / new_name) if str(p.parent) != "." else new_name

    def _temp_path(self, file_name: str) -> Path:
        """Return a unique temporary path inside the repository's .git directory.

        Temporary files, some of them plaintext, must not appear in the work
        tree, where they could be picked up and staged.

        Raises:
            SopsError: If .git is not a directory.
        """
        git_dir = self._repo_path / ".git"
        if not git_dir.is_dir():
            raise SopsError(
                f"Cannot write temporary file: '{git_dir}' is not a directory."
            )
        return git_dir / f"{file_name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"

    def _replace_with_private_file(self, target: Path, content: bytes) -> None:
        """Atomically replace ``target``, keeping its permissions.

        A new file can only be read by its owner. An existing file keeps its
        mode, as restore_plain_secrets_backup() does, so a secret another
        program reads (for example ESPHome under another user) stays
        readable. The temporary file is created with restricted permissions,
        widened only to the mode the replaced file already had, and removed
        again if writing or replacing fails.

        Raises:
            SopsError: If .git is not a directory.
            OSError: If the file cannot be written or replaced.
        """
        temp_file = self._temp_path(target.name)
        try:
            try:
                mode: int | None = stat.S_IMODE(os.stat(target).st_mode)
            except FileNotFoundError:
                mode = None
            fd = os.open(temp_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with open(fd, "wb") as f:
                if mode is not None:
                    os.fchmod(f.fileno(), mode)
                f.write(content)
            temp_file.replace(target)
        finally:
            with contextlib.suppress(OSError):
                temp_file.unlink(missing_ok=True)

    async def encrypt_file(self, plain_relative_path: str) -> bool:
        """Encrypt a plain secrets file to its encrypted counterpart.

        Returns True if the encrypted file was created or updated, False if skipped.
        """
        async with self._encryption_lock:
            return await self._encrypt_if_changed(plain_relative_path)

    async def _encrypt_if_changed(self, plain_relative_path: str) -> bool:
        """Do the work of encrypt_file(); the encryption lock must be held."""
        plain_file = self._repo_path / plain_relative_path
        target_rel = self.get_encrypted_relative_path(plain_relative_path)
        enc_file = self._repo_path / target_rel

        def _read_secret_and_sidecar() -> tuple[bytes, bytes | None] | None:
            if not plain_file.is_file():
                return None
            return plain_file.read_bytes(), _read_if_file(enc_file)

        try:
            contents = await asyncio.to_thread(_read_secret_and_sidecar)
        except OSError as err:
            _LOGGER.warning("Could not read secret file '%s': %s", plain_relative_path, err)
            return False
        if contents is None:
            return False
        content_bytes, sidecar_bytes = contents

        if sidecar_bytes is None and await self._is_empty_yaml(
            plain_relative_path, content_bytes
        ):
            # SOPS cannot encrypt a YAML file without data, and there is no
            # secret to protect yet. With a sidecar the error must surface,
            # or the sidecar would keep the removed secrets.
            _LOGGER.debug("Skipping '%s': it holds no YAML data", plain_relative_path)
            await self._record_hashes(plain_relative_path, content_bytes, None)
            return False

        if sidecar_bytes is not None:
            if await self._sidecar_holds(
                plain_relative_path, content_bytes, target_rel, sidecar_bytes
            ):
                await self._record_hashes(
                    plain_relative_path, content_bytes, sidecar_bytes
                )
                return False
            if await self._sidecar_moved(
                plain_relative_path, target_rel, sidecar_bytes
            ):
                # Encrypting would put older content over what Git brought in.
                if not self._plain_unchanged(plain_relative_path, content_bytes):
                    raise SopsConflictError(
                        f"'{plain_relative_path}' and its encrypted copy "
                        f"'{target_rel}' both changed since they were last in sync. "
                        "Nothing was overwritten. To keep the local file, delete "
                        f"'{target_rel}'. To keep the encrypted copy, delete "
                        f"'{plain_relative_path}' and commit again."
                    )
                await self.decrypt_file(
                    target_rel, plain_relative_path, expected=content_bytes
                )
                return False

        temp_enc = await asyncio.to_thread(self._temp_path, enc_file.name)

        # Ensure .sops.yaml exists if recipient is known
        if self._age_recipient:
            await self.ensure_sops_config()

        bin_path = await self.get_binary_path()

        def _prepare_output() -> bool:
            """Create the sidecar's directory; return whether .sops.yaml exists."""
            enc_file.parent.mkdir(parents=True, exist_ok=True)
            return (self._repo_path / ".sops.yaml").is_file()

        sops_config_exists = await asyncio.to_thread(_prepare_output)

        # Tell SOPS how to parse the plaintext instead of letting it guess from
        # an extension it may not recognise, such as .txt, .pem or .conf.
        content_type = self._sops_content_type(plain_relative_path)
        # The output type must be explicit too, or SOPS writes e.g. a dotenv
        # envelope for .env that decrypt_file() cannot read. JSON, which is
        # also valid YAML, marks sidecars named after the full plain name; see
        # _matching_plain_path().
        envelope_type = (
            "yaml" if plain_relative_path.endswith((".yaml", ".yml")) else "json"
        )
        args = [
            "--encrypt",
            "--input-type", content_type,
            "--output-type", envelope_type,
        ]
        # If .sops.yaml exists in repo, do NOT pass --age so SOPS uses the creation_rules
        # in .sops.yaml (enabling multi-recipient & team sharing).
        # Only pass --age as a fallback if .sops.yaml is absent.
        if not sops_config_exists:
            if self._age_recipient:
                args.extend(["--age", self._age_recipient])
            else:
                raise SopsConfigError(
                    "Cannot encrypt: No age recipient specified and no .sops.yaml found."
                )

        args.extend(["--output", str(temp_enc), str(plain_file)])

        def _install_sidecar() -> bytes:
            new_sidecar = temp_enc.read_bytes()
            temp_enc.replace(enc_file)
            return new_sidecar

        try:
            await self._run_sops_cmd(bin_path, *args)
            await self._verify_new_sidecar(
                temp_enc, envelope_type, content_type, content_bytes
            )
            new_sidecar = await _run_in_thread_to_completion(_install_sidecar)
        except Exception as err:
            await asyncio.to_thread(_remove_temp_file, temp_enc)
            raise SopsEncryptionError(
                f"Failed to encrypt '{plain_relative_path}': {self._redact_output(str(err))}"
            ) from err

        await self._record_hashes(plain_relative_path, content_bytes, new_sidecar)
        _LOGGER.info("Encrypted %s -> %s", plain_relative_path, target_rel)
        return True

    async def _verify_new_sidecar(
        self,
        sidecar_file: Path,
        envelope_type: str,
        content_type: str,
        content: bytes,
    ) -> None:
        """Refuse a sidecar that exposes a value or would change one.

        SOPS leaves values readable where .sops.yaml or a key name says so,
        and rewrites some YAML values and tags. The comparison needs the
        secret key, so without one only the exposure is checked.

        Raises:
            SopsEncryptionError: If the sidecar must not be installed.
        """
        if not await asyncio.to_thread(sidecar_file.is_file):
            raise SopsEncryptionError(f"SOPS did not produce output at {sidecar_file}")
        sidecar = await asyncio.to_thread(sidecar_file.read_bytes)
        readable = await asyncio.to_thread(_readable_entry, sidecar, envelope_type)
        if readable is not None:
            raise SopsEncryptionError(
                f"{readable} would stay unencrypted. Remove the setting in "
                ".sops.yaml or the key suffix that excludes it from encryption."
            )

        if content_type not in ("yaml", "json") or not self._age_key:
            return
        try:
            decrypted = await self._run_sops_cmd_bytes(
                await self.get_binary_path(),
                "--decrypt",
                "--input-type", envelope_type,
                "--output-type", content_type,
                str(sidecar_file),
            )
        except SopsError as err:
            raise SopsEncryptionError(
                "the configured age key cannot decrypt the result, so it could "
                f"never be restored. Check the recipients in .sops.yaml: {err}"
            ) from err
        before = await asyncio.to_thread(_parse_secret, content, content_type)
        after = await asyncio.to_thread(_parse_secret, decrypted, content_type)
        if before != after:
            raise SopsEncryptionError(
                "values would change when decrypted. Quote dates, times, large "
                "numbers and words such as yes or off, and write numbers "
                "without needless decimals (400 instead of 400.0). Tags such "
                "as !include and !env_var are not supported."
            )

    async def find_unencryptable_secret(self) -> str | None:
        """Return why a configured secret would be refused, or None.

        Checked before SOPS is enabled, so the user fixes a value right away
        instead of finding the secret held back after a commit. Each YAML or
        JSON secret is encrypted with a throwaway key and without
        .sops.yaml, decrypted again and compared, the way encryption does it.
        Nothing in the repository or the hash cache is written. Only file
        names are returned, never values.

        Raises:
            SopsError: If sops cannot be found or run at all.
        """
        plain_paths = await asyncio.to_thread(self.resolve_plain_secret_files)
        candidates = [
            path
            for path in plain_paths
            if self._sops_content_type(path) in ("yaml", "json")
        ]
        if not candidates:
            return None
        bin_path = await self.get_binary_path()
        throwaway_key, throwaway_recipient = generate_age_keypair()
        for plain_rel in candidates:
            content_type = self._sops_content_type(plain_rel)
            content = await asyncio.to_thread(
                _read_if_file, self._repo_path / plain_rel
            )
            if content is None or await self._is_empty_yaml(plain_rel, content):
                continue
            config = await asyncio.to_thread(self._temp_path, "sops-check-config")
            sidecar = await asyncio.to_thread(self._temp_path, "sops-check")

            def _write_empty_config(path: Path = config) -> None:
                path.write_bytes(b"")

            try:
                await asyncio.to_thread(_write_empty_config)
                await self._exec_sops(
                    bin_path,
                    "--config", str(config),
                    "--encrypt",
                    "--age", throwaway_recipient,
                    "--input-type", content_type,
                    "--output-type", content_type,
                    "--output", str(sidecar),
                    str(self._repo_path / plain_rel),
                )
                decrypted = await self._exec_sops(
                    bin_path,
                    "--config", str(config),
                    "--decrypt",
                    "--input-type", content_type,
                    "--output-type", content_type,
                    str(sidecar),
                    age_key=throwaway_key,
                )
                before = await asyncio.to_thread(_parse_secret, content, content_type)
                after = await asyncio.to_thread(_parse_secret, decrypted, content_type)
            except SopsEncryptionError:
                return f"{plain_rel}: the file could not be parsed"
            except SopsError as err:
                return f"{plain_rel}: {self._redact_output(str(err))}"
            finally:
                await asyncio.to_thread(_remove_temp_file, config)
                await asyncio.to_thread(_remove_temp_file, sidecar)
            if before != after:
                return (
                    f"{plain_rel}: values would change when decrypted. Quote "
                    "dates, times, large numbers and words such as yes or off, "
                    "and write numbers without needless decimals (400 instead "
                    "of 400.0). Tags such as !include and !env_var are not "
                    "supported."
                )
        return None

    async def _is_empty_yaml(self, plain_relative_path: str, content: bytes) -> bool:
        """Return whether a YAML secret is empty or holds only comments."""
        if self._sops_content_type(plain_relative_path) != "yaml":
            return False
        try:
            return await asyncio.to_thread(yaml.safe_load, content) is None
        except (yaml.YAMLError, UnicodeDecodeError):
            return False

    def _cached_match(
        self, plain_relative_path: str, content: bytes, sidecar: bytes
    ) -> bool | None:
        """Return whether the cache shows ``sidecar`` holds ``content``.

        None means the cache does not know this sidecar.
        """
        entry = self._hashes.get(plain_relative_path)
        if entry is None or entry["sidecar"] != hashlib.sha256(sidecar).hexdigest():
            return None
        return entry["plain"] == hashlib.sha256(content).hexdigest()

    async def _sidecar_moved(
        self, plain_relative_path: str, enc_relative_path: str, sidecar: bytes
    ) -> bool:
        """Return whether Git moved a sidecar on from the last sync.

        Only a committed state counts as that base: a sidecar that was written
        but never committed and then reset holds nothing newer than the
        plaintext. False without a cache entry or a way to ask Git.
        """
        entry = self._hashes.get(plain_relative_path)
        if entry is None or entry["sidecar"] == hashlib.sha256(sidecar).hexdigest():
            return False
        if entry["sidecar"] is None:
            return True
        if self.is_committed is None:
            return False
        return await self.is_committed(
            enc_relative_path,
            {"sha1": entry.get("blob"), "sha256": entry.get("blob_sha256")},
        )

    def _plain_unchanged(self, plain_relative_path: str, content: bytes) -> bool:
        """Return whether a plaintext is still the one that was last in sync."""
        entry = self._hashes.get(plain_relative_path)
        return entry is not None and entry["plain"] == hashlib.sha256(content).hexdigest()

    async def adopt_changed_sidecars(self) -> None:
        """Decrypt sidecars that moved while their plaintext stayed as it was.

        Covers changes that arrived without being decrypted, such as an
        interrupted pull or Git commands run outside the integration. A secret
        edited as well is left for encryption to report. A sidecar whose
        plaintext never existed here, as in a fresh clone or after setting
        up a new instance, is decrypted too; there is nothing to overwrite.

        Raises:
            SopsError: If a sidecar or secret cannot be read or decrypted.
        """
        async with self._encryption_lock:
            pairs = await asyncio.to_thread(self.resolve_encrypted_secret_files)
            for enc_rel, plain_rel in pairs:
                if plain_rel not in self._hashes:
                    if not self._age_key:
                        continue
                    missing = await asyncio.to_thread(
                        lambda rel=plain_rel: not os.path.lexists(
                            self._repo_path / rel
                        )
                    )
                    if missing:
                        await self.decrypt_file(enc_rel, plain_rel, expected=None)
                    continue

                def _read_pair() -> tuple[bytes, bytes | None]:
                    return (
                        (self._repo_path / enc_rel).read_bytes(),
                        _read_if_file(self._repo_path / plain_rel),
                    )

                try:
                    sidecar, plain = await asyncio.to_thread(_read_pair)
                except OSError as err:
                    raise SopsError(f"Could not read '{plain_rel}': {err}") from err
                if (
                    plain is None or self._plain_unchanged(plain_rel, plain)
                ) and await self._sidecar_moved(plain_rel, enc_rel, sidecar):
                    await self.decrypt_file(enc_rel, plain_rel, expected=plain)

    async def unsynced_secrets(self) -> list[str]:
        """Return the secrets that changed since they were last encrypted.

        Plaintext secrets are ignored by Git, so a change to one alone never
        shows up in "git status". Only hashes are compared; SOPS is not run.
        A secret that was never encrypted counts as changed.
        """

        def _check() -> list[str]:
            changed = []
            for plain_rel in self.resolve_plain_secret_files():
                content = _read_if_file(self._repo_path / plain_rel)
                if content is not None and not self._plain_unchanged(
                    plain_rel, content
                ):
                    changed.append(plain_rel)
            return changed

        try:
            return await asyncio.to_thread(_check)
        except (OSError, SopsError) as err:
            _LOGGER.debug("Could not check secrets for changes: %s", err)
            return []

    async def prefer_plaintext(self, plain_relative_paths: Sequence[str]) -> None:
        """Let these plaintexts replace their sidecars on the next encryption.

        Forgets what was last in sync, so a sidecar that changed since then no
        longer counts as the newer side. For files the user confirmed.
        """
        async with self._encryption_lock:
            for plain_rel in plain_relative_paths:
                self._hashes.pop(plain_rel, None)
            await self._save_hashes()

    def sync_state(self) -> dict[str, dict[str, str | None]]:
        """Return a snapshot of what was last in sync, for a rollback."""
        return {rel: dict(entry) for rel, entry in self._hashes.items()}

    async def restore_sync_state(
        self, state: dict[str, dict[str, str | None]]
    ) -> None:
        """Return to a snapshot taken before a rolled back operation."""
        self._hashes = {rel: dict(entry) for rel, entry in state.items()}
        await self._save_hashes()

    async def _sidecar_holds(
        self,
        plain_relative_path: str,
        content: bytes,
        enc_relative_path: str,
        sidecar: bytes,
    ) -> bool:
        """Return whether a sidecar holds the secret in ``content``.

        The hash cache answers when it knows this very sidecar. Otherwise,
        for example after the sidecar was reverted by Git or on a second
        instance that has the same plaintext but no cache yet, the sidecar is
        decrypted and its data compared, ignoring formatting; any failure to
        decrypt counts as a difference. Re-encrypting an unchanged secret
        would give a new sidecar every time and conflict with other clones.
        """
        known = self._cached_match(plain_relative_path, content, sidecar)
        if known is not None:
            return known
        if not self._age_key:
            return False
        try:
            decrypted = await self._decrypt_content(
                enc_relative_path, plain_relative_path
            )
            return await asyncio.to_thread(
                _same_secret,
                decrypted,
                content,
                self._sops_content_type(plain_relative_path),
            )
        except SopsError as err:
            _LOGGER.debug(
                "Could not compare '%s' with its sidecar: %s", plain_relative_path, err
            )
            return False

    async def check_sidecars(self) -> SidecarCheck:
        """Decrypt every configured sidecar and compare it, writing nothing.

        Without a key only the sidecars are listed. A plaintext counts as
        equal when the hash cache shows it was encrypted from or decrypted
        to this very sidecar, as on a commit.
        """
        pairs = await asyncio.to_thread(self.resolve_encrypted_secret_files)
        undecryptable: list[str] = []
        differing: list[str] = []
        differing_digests: list[tuple[str, str]] = []
        if not self._age_key:
            return SidecarCheck([plain for _, plain in pairs], [], [], [])
        for enc_rel, plain_rel in pairs:
            try:
                sidecar, current = await asyncio.to_thread(
                    lambda enc=enc_rel, plain=plain_rel: (
                        (self._repo_path / enc).read_bytes(),
                        _read_if_file(self._repo_path / plain),
                    )
                )
                content = await self._decrypt_content(enc_rel, plain_rel)
            except (OSError, SopsError) as err:
                _LOGGER.debug("Could not decrypt '%s': %s", enc_rel, err)
                undecryptable.append(plain_rel)
                continue
            if (
                current is not None
                and not self._cached_match(plain_rel, current, sidecar)
                and not await asyncio.to_thread(
                    _same_secret,
                    current,
                    content,
                    self._sops_content_type(plain_rel),
                )
            ):
                differing.append(plain_rel)
                differing_digests.append(
                    (
                        hashlib.sha256(current).hexdigest(),
                        hashlib.sha256(sidecar).hexdigest(),
                    )
                )
        return SidecarCheck(
            [plain for _, plain in pairs],
            undecryptable,
            differing,
            differing_digests,
        )

    async def decrypt_file(
        self,
        enc_relative_path: str,
        plain_relative_path: str | None = None,
        *,
        expected: bytes | None | object = _ANY_CONTENT,
    ) -> bool:
        """Decrypt an encrypted secrets file to its plain counterpart.

        Validates YAML structure before atomically writing to target. With
        ``expected``, the plaintext must still hold exactly that, None meaning
        it is absent.
        Returns True if decrypted successfully.

        Raises:
            SopsDecryptionError: If decryption, validation or writing fails,
                or the sidecar or plaintext path is reached through a symlink.
        """
        enc_file = self._repo_path / enc_relative_path
        if not await asyncio.to_thread(enc_file.is_file):
            return False

        if not self._age_key:
            raise SopsConfigError(
                "Cannot decrypt: no age secret key is configured."
            )

        target_rel = plain_relative_path or self.get_plain_relative_path(enc_relative_path)
        plain_file = self._repo_path / target_rel

        def _read_sidecar_and_secret() -> tuple[bytes, bytes | None]:
            for rel_path in (enc_relative_path, target_rel):
                if self._is_reached_through_symlink(rel_path):
                    raise SopsDecryptionError(
                        f"Refusing to decrypt: '{rel_path}' is reached through a symlink."
                    )
            try:
                return enc_file.read_bytes(), _read_if_file(plain_file)
            except OSError as err:
                raise SopsDecryptionError(
                    f"Could not read '{enc_relative_path}' or '{target_rel}': {err}"
                ) from err

        sidecar_bytes, current = await asyncio.to_thread(_read_sidecar_and_secret)
        if expected is not _ANY_CONTENT and current != expected:
            raise SopsDecryptionError(
                f"'{target_rel}' was saved meanwhile and was left as it is."
            )
        # Leave a plaintext alone, formatting included, that this very sidecar
        # was encrypted from or decrypted to.
        if current is not None and self._cached_match(
            target_rel, current, sidecar_bytes
        ):
            return True

        output_bytes = await self._decrypt_content(enc_relative_path, target_rel)
        try:
            if current != output_bytes:

                def _write_secret() -> None:
                    # Checked in the writing thread: SOPS took a while, and a
                    # secret saved meanwhile must not be replaced.
                    if _read_if_file(plain_file) != current:
                        raise SopsDecryptionError(
                            "it was saved while being decrypted and was left as it is"
                        )
                    plain_file.parent.mkdir(parents=True, exist_ok=True)
                    self._replace_with_private_file(plain_file, output_bytes)

                await _run_in_thread_to_completion(_write_secret)
                _LOGGER.info("Decrypted %s -> %s", enc_relative_path, target_rel)
        except (OSError, SopsError) as err:
            raise SopsDecryptionError(
                f"Failed to write decrypted file '{target_rel}': {err}"
            ) from err
        await self._record_hashes(target_rel, output_bytes, sidecar_bytes)
        return True

    async def _decrypt_content(
        self, enc_relative_path: str, plain_relative_path: str
    ) -> bytes:
        """Return the validated plaintext a sidecar holds, writing nothing.

        Raises:
            SopsDecryptionError: If decryption or validation fails.
        """
        # The envelope (the .enc.* file itself) is always YAML/JSON; the
        # content it wraps may not be. Passing --output-type explicitly makes
        # SOPS unwrap non-YAML/JSON secrets back to their original raw bytes.
        envelope_type = self._sops_envelope_type(enc_relative_path)
        content_type = self._sops_content_type(plain_relative_path)
        is_binary_content = content_type == "binary"

        decrypt_args = (
            "--decrypt",
            "--input-type", envelope_type,
            "--output-type", content_type,
            str(self._repo_path / enc_relative_path),
        )
        try:
            bin_path = await self.get_binary_path()
            if is_binary_content:
                output_bytes = await self._run_sops_cmd_bytes(bin_path, *decrypt_args)
            else:
                output_text = await self._run_sops_cmd(bin_path, *decrypt_args)
                output_bytes = output_text.encode("utf-8")
        except Exception as err:
            raise SopsDecryptionError(
                f"Failed to decrypt '{enc_relative_path}': {self._redact_output(str(err))}"
            ) from err

        if is_binary_content:
            return output_bytes

        def _validate_content() -> None:
            if content_type == "json":
                parsed = json.loads(output_bytes.decode("utf-8"))
            else:
                parsed = yaml.safe_load(output_bytes.decode("utf-8"))
            if not isinstance(parsed, dict) and parsed is not None:
                raise SopsDecryptionError(
                    f"Decrypted '{enc_relative_path}' is not a valid dictionary mapping."
                )

        try:
            await asyncio.to_thread(_validate_content)
        except json.JSONDecodeError as err:
            # json's error text (e.g. "Expecting value: line 3 column 1
            # (char 12)") never embeds the source content, so it is safe
            # to include as-is.
            raise SopsDecryptionError(
                f"Decrypted '{enc_relative_path}' contains invalid JSON syntax: {err}"
            ) from err
        except yaml.YAMLError as err:
            # PyYAML's str(err) embeds a snippet of the offending line,
            # which is decrypted secret content. Report only the location.
            mark = getattr(err, "problem_mark", None)
            location = (
                f"line {mark.line + 1}, column {mark.column + 1}"
                if mark is not None
                else "unknown location"
            )
            problem = getattr(err, "problem", None) or "invalid YAML syntax"
            raise SopsDecryptionError(
                f"Decrypted '{enc_relative_path}' contains invalid YAML syntax "
                f"at {location}: {problem}"
            ) from err
        except UnicodeDecodeError as err:
            raise SopsDecryptionError(
                f"Decrypted '{enc_relative_path}' is not valid UTF-8 text"
            ) from err
        return output_bytes

    @staticmethod
    def _safe_glob(root: Path, pat: str) -> list[Path]:
        """Glob paths case-insensitively.

        Rejects any pattern containing a '..' path segment and drops any
        glob result that resolves outside ``root``, so a misconfigured pattern
        cannot read or write files outside the repository.
        """
        cleaned = pat.lstrip("/")
        if any(part == ".." for part in cleaned.split("/")):
            _LOGGER.warning(
                "Rejected secrets file pattern with parent-directory traversal: %s",
                pat,
            )
            return []

        results = list(root.glob(cleaned, case_sensitive=False))

        root_resolved = root.resolve()
        safe_results = []
        for p in results:
            try:
                p.resolve().relative_to(root_resolved)
            except ValueError:
                _LOGGER.warning(
                    "Ignoring '%s': it resolves outside the repository", p
                )
                continue
            safe_results.append(p)
        return safe_results

    @staticmethod
    def _is_internal_path(relative_path: str) -> bool:
        """Return whether a path lies in Git metadata or Home Assistant storage."""
        parts = Path(relative_path).parts
        return bool(parts) and (parts[0] == ".storage" or ".git" in parts)

    @classmethod
    def _is_excluded_secret_path(cls, relative_path: str) -> bool:
        """Return whether a matching path must never count as a plain secret."""
        name = Path(relative_path).name.lower()
        return (
            cls._is_internal_path(relative_path)
            or name.endswith((".enc.yaml", ".enc.yml", ".enc.json"))
            or name.endswith((".sops.yaml", ".sops.yml"))
            or ".example." in name
            or ".sample." in name
            or ".template." in name
        )

    @property
    def age_key(self) -> str:
        """The configured age secret key, for keeping it out of Git."""
        return self._age_key

    def is_plain_secret_path(self, relative_path: str) -> bool:
        """Return whether a repo-relative path names a configured plain secret.

        Only the path string is examined, so the file need not exist. The
        path must be relative and normalized, as Git reports it.
        """
        if (
            not relative_path
            or relative_path.startswith("/")
            or posixpath.normpath(relative_path) != relative_path
            or ".." in relative_path.split("/")
        ):
            return False
        if self._is_excluded_secret_path(relative_path):
            return False
        return any(
            _glob_to_regex(pattern).match(relative_path)
            for pattern in self._secrets_files
        )

    def _is_reached_through_symlink(self, relative_path: str) -> bool:
        """Return whether the file or a parent inside the repository is a link."""
        current = self._repo_path
        for part in Path(relative_path).parts:
            current /= part
            if current.is_symlink():
                return True
        return False

    def _check_symlinked_secret(self, relative_path: str) -> None:
        """Accept a symlinked match only if its target is handled on its own.

        Git commits a link, not its content. Encrypting through the link would
        either duplicate a secret that is already handled or pull an unrelated
        file into a sidecar.

        Raises:
            SopsConfigError: If the target is not a configured plain secret.
        """
        target = (self._repo_path / relative_path).resolve()
        target_rel = target.relative_to(self._repo_path.resolve()).as_posix()
        if not self.is_plain_secret_path(target_rel):
            raise SopsConfigError(
                f"Secret file '{relative_path}' is a symlink to '{target_rel}', "
                "which is not a configured secret file. Replace the link with a "
                "regular file or configure the target as a secret file."
            )
        _LOGGER.debug(
            "Skipping symlink '%s': its target '%s' is a configured secret",
            relative_path,
            target_rel,
        )

    def resolve_plain_secret_files(self) -> list[str]:
        """Resolve configured files and glob patterns to existing relative filepaths.

        Raises:
            SopsConfigError: If a match is a symlink to a file inside the
                repository that is not itself a configured secret.
        """
        found: set[str] = set()
        for pattern in self._secrets_files:
            paths = self._safe_glob(self._repo_path, pattern)
            for path in paths:
                if path.is_file():
                    try:
                        rel = str(path.relative_to(self._repo_path))
                    except ValueError:
                        continue
                    if self._is_excluded_secret_path(rel):
                        continue
                    if self._is_reached_through_symlink(rel):
                        self._check_symlinked_secret(rel)
                        continue
                    found.add(rel)

        return sorted(found)

    def _is_json_envelope(self, enc_relative_path: str) -> bool:
        """Return whether a sidecar is written as JSON, whatever its name."""
        try:
            content = (self._repo_path / enc_relative_path).read_bytes()
        except OSError:
            return False
        return content.lstrip().startswith(b"{")

    def _matching_plain_path(self, enc_rel: str, pattern: str) -> str | None:
        """Return the plain name matching ``pattern`` that a sidecar stands for.

        ``get_encrypted_relative_path`` is not injective: ``k.pem`` and
        ``k.pem.yaml`` both become ``k.pem.enc.yaml``. Reversing the name
        without context guesses wrong for extensions it does not know, which
        would decrypt a secret to an unexpected filename that no ignore rule
        covers. The pattern tells which original name is intended. If it
        matches both, the envelope decides: encrypt_file() writes JSON unless
        the plain name ends in .yaml or .yml, so a JSON envelope in a .yaml
        sidecar stands for the name without the added extension.
        """
        lower = enc_rel.lower()
        regex = _glob_to_regex(pattern)
        for suffix in (".enc.yaml", ".enc.yml", ".enc.json"):
            if not lower.endswith(suffix):
                continue
            base = enc_rel[: -len(suffix)]
            candidates = [
                candidate
                for candidate in (base + suffix[len(".enc") :], base)
                if self.get_encrypted_relative_path(candidate) == enc_rel
                and regex.match(candidate)
            ]
            if len(candidates) == 2 and self._is_json_envelope(enc_rel):
                return base
            return candidates[0] if candidates else None
        return None

    def _find_sidecars(
        self, patterns: Sequence[str]
    ) -> tuple[dict[str, str], list[str]]:
        """Find the sidecars belonging to secret files or patterns.

        A sidecar belongs to a pattern that matches its own name or a plain
        name it can stand for.

        Returns the plain path of each sidecar, and the sidecars that are left
        out because they are reached through a symlink.
        """
        pairs: dict[str, str] = {}
        patterns = [
            pattern.strip()
            for pattern in patterns
            if pattern.strip() and not pattern.strip().startswith("#")
        ]

        def _sidecars_matching(glob_pattern: str) -> list[str]:
            found: list[str] = []
            for path in self._safe_glob(self._repo_path, glob_pattern):
                if not path.is_file():
                    continue
                try:
                    enc_rel = str(path.relative_to(self._repo_path))
                except ValueError:
                    continue
                if not self._is_internal_path(enc_rel):
                    found.append(enc_rel)
            return found

        for pattern in patterns:
            for enc_rel in _sidecars_matching(self.get_encrypted_relative_path(pattern)):
                plain_rel = self._matching_plain_path(
                    enc_rel, pattern
                ) or self.get_plain_relative_path(enc_rel)
                if not self._is_excluded_secret_path(plain_rel):
                    pairs[enc_rel] = plain_rel

        # Wildcard and extensionless patterns do not name every sidecar suffix
        for suffix in (".enc.yaml", ".enc.yml", ".enc.json"):
            for enc_rel in _sidecars_matching(f"**/*{suffix}"):
                if enc_rel in pairs:
                    continue
                for pattern in patterns:
                    plain_rel = self._matching_plain_path(enc_rel, pattern)
                    if plain_rel and not self._is_excluded_secret_path(plain_rel):
                        pairs[enc_rel] = plain_rel
                        break

        linked = sorted(
            enc_rel for enc_rel in pairs if self._is_reached_through_symlink(enc_rel)
        )
        for enc_rel in linked:
            del pairs[enc_rel]
        return pairs, linked

    def resolve_encrypted_secret_files(self) -> list[tuple[str, str]]:
        """Find encrypted files (.enc.yaml, .enc.json) matching configured secrets.

        Only the configured patterns are considered. This intentionally does NOT
        discover arbitrary ``*.enc.*`` files anywhere in the repository:
        - it would decrypt third-party/unrelated ``.enc.*`` files (e.g. under
          ``www/`` or ``node_modules/``), causing unrelated pulls/restores to
          fail and roll back;
        - it would silently produce a plaintext file for any ``.enc.*`` sidecar
          a remote pushes, even one outside the user's configured secrets, which
          may not be covered by the .gitignore protection this integration adds.

        Sidecars reached through a symlink are skipped with a warning.

        Returns a list of tuples: (enc_relative_path, plain_relative_path).
        """
        pairs, linked = self._find_sidecars(self._secrets_files)
        for enc_rel in linked:
            _LOGGER.warning("Ignoring '%s': it is reached through a symlink", enc_rel)
        return sorted(pairs.items())

    async def sync_secrets_to_encrypted(
        self,
        plain_paths: Sequence[str] | None = None,
        *,
        skipped: list[SopsError] | None = None,
    ) -> list[str]:
        """Encrypt plain secret files to .enc.yaml/.enc.json.

        Args:
            plain_paths: Repository-relative plain secrets to encrypt; None
                encrypts every configured secret that exists.
            skipped: If given, a secret that SOPS fails to encrypt is left
                with its current sidecar and its error is appended here
                instead of being raised. Conflicts and missing settings or
                binaries are still raised.

        Returns list of encrypted relative filepaths that were processed.
        """
        # Ensure .gitignore does not ignore .enc.* files
        await self.ensure_sops_gitignore()

        plain_files = (
            plain_paths
            if plain_paths is not None
            else await asyncio.to_thread(self.resolve_plain_secret_files)
        )
        processed: list[str] = []
        for rel_path in plain_files:
            try:
                if await self.encrypt_file(rel_path):
                    processed.append(self.get_encrypted_relative_path(rel_path))
            except SopsError as err:
                _LOGGER.error("Could not encrypt secret file '%s': %s", rel_path, err)
                err.files = err.files or [rel_path]
                if skipped is None or type(err) is not SopsEncryptionError:
                    raise
                skipped.append(err)
        return processed

    async def encrypt_secrets(self, files: Sequence[str] | None = None) -> list[str]:
        """Encrypt configured secrets to their sidecars on request.

        Args:
            files: Repository-relative plain secrets to encrypt; None encrypts
                every configured secret that exists.

        Returns the sidecar paths that were written.

        Raises:
            SopsConfigError: If a requested file is not an existing configured
                secret inside the repository (naming every such file; nothing
                is encrypted then).
            SopsError: If encrypting fails.
        """
        if files is not None:
            existing = await asyncio.to_thread(self.resolve_plain_secret_files)
            self._reject_unknown_files(files, existing)
        return await self.sync_secrets_to_encrypted(
            list(dict.fromkeys(files)) if files is not None else None
        )

    async def sync_encrypted_to_secrets(
        self,
        pairs: Sequence[tuple[str, str]] | None = None,
        written: dict[str, bytes] | None = None,
    ) -> list[str]:
        """Decrypt all existing encrypted secret files to plain secrets.yaml.

        Args:
            pairs: (sidecar, plain) relative paths to decrypt, as returned by
                resolve_encrypted_secret_files(); None decrypts all of them.
            written: Receives the content of each plain file right after it
                was decrypted, even if a later one fails.

        Returns list of plain relative filepaths that were restored.
        Path.glob() is blocking I/O and must run in an executor thread.
        """
        enc_pairs = (
            pairs
            if pairs is not None
            else await asyncio.to_thread(self.resolve_encrypted_secret_files)
        )
        restored: list[str] = []
        for enc_rel, plain_rel in enc_pairs:
            try:
                decrypted = await self.decrypt_file(enc_rel, plain_rel)
                if decrypted:
                    restored.append(plain_rel)
                    if written is not None:
                        written[plain_rel] = await asyncio.to_thread(
                            (self._repo_path / plain_rel).read_bytes
                        )
            except SopsError as err:
                _LOGGER.error("Could not decrypt secret file '%s': %s", enc_rel, err)
                raise
        return restored

    async def decrypt_secrets(self, files: Sequence[str] | None = None) -> list[str]:
        """Decrypt configured secrets from their sidecars on request.

        A plaintext is written only if it is missing or still holds what was
        last encrypted from or decrypted to it, so an edit that is not
        encrypted yet is never overwritten. Every plaintext is checked before
        any is written, in the same worker thread call as the writes.

        Args:
            files: Repository-relative plain secrets to decrypt; None decrypts
                every configured secret that has a sidecar.

        Returns the plain paths that were written.

        Raises:
            SopsConfigError: If no age key is configured.
            SopsDecryptionError: If a plaintext holds an edit that is not
                encrypted yet (naming every such file; nothing is written
                then), or if decrypting or writing fails.
        """
        if not self._age_key:
            raise SopsConfigError("Cannot decrypt: no age secret key is configured.")

        async with self._encryption_lock:
            pairs = await asyncio.to_thread(self.resolve_encrypted_secret_files)
            if files is not None:
                self._reject_unknown_files(files, [plain for _, plain in pairs])
                wanted = set(files)
                pairs = [pair for pair in pairs if pair[1] in wanted]

            def _read_sidecars_and_secrets() -> dict[str, tuple[bytes, bytes | None]]:
                return {
                    plain_rel: (
                        (self._repo_path / enc_rel).read_bytes(),
                        _read_if_file(self._repo_path / plain_rel),
                    )
                    for enc_rel, plain_rel in pairs
                }

            try:
                contents = await asyncio.to_thread(_read_sidecars_and_secrets)
            except OSError as err:
                raise SopsDecryptionError(f"Could not read secret files: {err}") from err

            outputs: dict[str, bytes] = {}
            for enc_rel, plain_rel in pairs:
                sidecar, current = contents[plain_rel]
                # This very sidecar was encrypted from or decrypted to it.
                if current is not None and self._cached_match(plain_rel, current, sidecar):
                    continue
                try:
                    outputs[plain_rel] = await self._decrypt_content(enc_rel, plain_rel)
                except SopsError as err:
                    err.files = err.files or [plain_rel]
                    raise

            # An entry without a sidecar records a plaintext that was never
            # encrypted, such as one holding only comments.
            last_plain_hashes = {
                plain_rel: entry["plain"]
                for plain_rel, entry in self._hashes.items()
                if plain_rel in outputs and entry["sidecar"] is not None
            }
            in_sync: list[str] = []
            try:
                return await _run_in_thread_to_completion(
                    functools.partial(
                        self._write_unedited_secrets,
                        outputs,
                        last_plain_hashes,
                        in_sync,
                    )
                )
            finally:
                for plain_rel in in_sync:
                    await self._record_hashes(
                        plain_rel, outputs[plain_rel], contents[plain_rel][0]
                    )

    @staticmethod
    def _reject_unknown_files(files: Sequence[str], known: Sequence[str]) -> None:
        """Reject requested secret files that are not among ``known``.

        Raises:
            SopsConfigError: Naming every unknown file.
        """
        known_files = set(known)
        unknown = [rel for rel in files if rel not in known_files]
        if unknown:
            raise SopsConfigError(
                "These are not configured secret files inside the repository "
                f"that can be processed: {', '.join(repr(rel) for rel in unknown)}"
            )

    def _write_unedited_secrets(
        self,
        outputs: Mapping[str, bytes],
        last_plain_hashes: Mapping[str, str],
        in_sync: list[str],
    ) -> list[str]:
        """Write decrypted secrets unless a plaintext holds an unencrypted edit.

        ``last_plain_hashes`` holds the SHA-256 of what was last encrypted
        from or decrypted to each plaintext. ``in_sync`` receives each
        plaintext as soon as it holds its decrypted content, also when a
        later one fails.

        Raises:
            SopsDecryptionError: Before writing anything if a plaintext differs
                from both its decrypted content and what was last encrypted
                from or decrypted to it, or is reached through a symlink; or
                if writing fails.
        """
        to_write: list[str] = []
        edited: list[str] = []
        for plain_rel, output in outputs.items():
            if self._is_reached_through_symlink(plain_rel):
                raise SopsDecryptionError(
                    f"Refusing to decrypt: '{plain_rel}' is reached through a symlink.",
                    files=[plain_rel],
                )
            plain_file = self._repo_path / plain_rel
            try:
                current = _read_if_file(plain_file)
            except OSError as err:
                raise SopsDecryptionError(
                    f"Could not read '{plain_rel}': {err}", files=[plain_rel]
                ) from err
            if current == output:
                in_sync.append(plain_rel)
                continue
            if current is None or (
                last_plain_hashes.get(plain_rel)
                == hashlib.sha256(current).hexdigest()
            ):
                to_write.append(plain_rel)
            else:
                edited.append(plain_rel)

        if edited:
            raise SopsDecryptionError(
                "Not decrypting: these secret files hold changes that are not "
                f"encrypted yet: {', '.join(repr(rel) for rel in edited)}. "
                "Encrypt them to keep the changes, or move them away to "
                "restore them from their encrypted copies.",
                files=edited,
            )

        for plain_rel in to_write:
            plain_file = self._repo_path / plain_rel
            try:
                plain_file.parent.mkdir(parents=True, exist_ok=True)
                self._replace_with_private_file(plain_file, outputs[plain_rel])
            except (OSError, SopsError) as err:
                raise SopsDecryptionError(
                    f"Failed to write decrypted file '{plain_rel}': {err}",
                    files=[plain_rel],
                ) from err
            in_sync.append(plain_rel)
            _LOGGER.info("Decrypted %s", plain_rel)
        return to_write

    def backup_plain_secrets(self) -> dict[str, bytes | None]:
        """Snapshot current contents of all plain secret files for atomic rollback.

        Covers existing plain secrets and the plain targets of all encrypted
        sidecars. Returns a dictionary mapping relative plain paths to their
        bytes, or None if the file did not exist. Paths reached through a
        symlink are left out: decryption never writes to them.

        Raises:
            SopsError: If an existing file cannot be read. Rollback would
                otherwise treat it as absent and delete it.
            SopsConfigError: If a plain secret is an unsupported symlink.
        """
        plain_paths = set(self.resolve_plain_secret_files())
        plain_paths.update(
            plain_rel for _, plain_rel in self.resolve_encrypted_secret_files()
        )

        backup: dict[str, bytes | None] = {}
        for plain_rel in sorted(plain_paths):
            plain_file = self._repo_path / plain_rel
            try:
                if self._is_reached_through_symlink(plain_rel):
                    continue
                backup[plain_rel] = plain_file.read_bytes()
            except (FileNotFoundError, NotADirectoryError):
                backup[plain_rel] = None
            except OSError as err:
                raise SopsError(
                    f"Could not back up secret file '{plain_rel}': {err}"
                ) from err
        return backup

    def restore_plain_secrets_backup(
        self, backup: dict[str, bytes | None]
    ) -> None:
        """Restore plain secret files from a previous backup snapshot.

        Only files whose content differs are written; an existing file keeps
        its permissions and a new one gets mode 0600. The hash cache needs no
        reset: its entries name the sidecar content they belong to, so a
        restored edit still differs from the reset sidecar. Nothing is written
        or deleted through a symlink. A failure never stops the remaining files
        from being restored.

        Raises:
            SopsError: After all files were tried, naming every file that
                could not be restored. The backup may hold the only copy of
                those secrets. Callers rolling back after another error must
                log this one loudly and not let it mask the original error.
        """
        failures: list[str] = []
        for plain_rel, content in backup.items():
            plain_file = self._repo_path / plain_rel
            try:
                if self._is_reached_through_symlink(plain_rel):
                    raise SopsError("path is reached through a symlink")
                if content is None:
                    if plain_file.is_file():
                        plain_file.unlink()
                    continue
                try:
                    current_mode = plain_file.stat().st_mode
                    if plain_file.read_bytes() == content:
                        continue
                except FileNotFoundError:
                    current_mode = None
                plain_file.parent.mkdir(parents=True, exist_ok=True)
                self._replace_with_private_file(plain_file, content)
                if current_mode is not None:
                    plain_file.chmod(stat.S_IMODE(current_mode))
            except (OSError, SopsError) as err:
                failures.append(f"'{plain_rel}' ({err})")

        if failures:
            raise SopsError(f"Could not restore secret files: {'; '.join(failures)}")
