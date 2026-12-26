"""Git operations manager for git-ha-ppens."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from .const import (
    DEFAULT_GITIGNORE_ENTRIES,
    DEFAULT_TOKEN_AUTH_USERNAME,
    PUSH_REJECTED_EMAIL_PRIVACY,
    PUSH_REJECTED_FILE_TOO_LARGE,
    PUSH_REJECTED_NON_FAST_FORWARD,
    PUSH_REJECTED_OTHER,
    PUSH_REJECTED_PROTECTED_BRANCH,
    SECRET_PATTERNS,
    SSH_SIGNING_MIN_GIT_VERSION,
    is_local_http_remote_url,
)
from .sops_manager import SopsError, SopsManager, age_secret_to_recipient

_LOGGER = logging.getLogger(__name__)

_STALE_INDEX_LOCK_SECONDS = 15 * 60

# Lower-case fragments of Git/remote messages that unambiguously indicate
# rejected or missing credentials. Generic "repository not found" messages are
# intentionally excluded because they also cover typos in the remote URL.
_REMOTE_AUTH_ERROR_MARKERS: tuple[str, ...] = (
    "authentication failed",
    "invalid username or token",
    "invalid username or password",
    "invalid credentials",
    "bad credentials",
    "could not read username",
    "could not read password",
    "the requested url returned error: 401",
    "the requested url returned error: 403",
    "http basic: access denied",
    "authorization failed",
    "permission denied (publickey",
    "token has expired",
)
_REMOTE_PERMISSION_DENIED = re.compile(r"permission to \S+ denied to ")

# "git commit" reports every failed signature with this line. Disk or
# permission problems while writing the object print it as well, so it is
# only treated as a signing failure together with one of the signer markers.
_COMMIT_OBJECT_WRITE_FAILED = "failed to write commit object"
# Lower-case fragments of ssh-keygen/Git output when a commit cannot be signed
# (missing, unreadable, encrypted or invalid key, outdated OpenSSH).
_COMMIT_SIGNING_ERROR_MARKERS: tuple[str, ...] = (
    "couldn't load public key",
    "no private key found",
    "load key",
    "passphrase",
    "-y sign",
    "failed to sign",
    "ssh-keygen",
    "signing key",
)

# Signing a single test buffer is instantaneous; a slow signer means it is
# waiting for input that will never arrive in Home Assistant.
_SIGNING_TEST_TIMEOUT_SECONDS = 15
_GIT_VERSION_PATTERN = re.compile(r"git version (\d+)\.(\d+)")

# Lower-case fragments of Git output that mean the remote (or Git itself, for a
# diverged branch) refused the push. "[remote failure]" and transport errors are
# intentionally excluded because they can succeed on a plain retry.
_PUSH_REJECTED_MARKERS: tuple[str, ...] = (
    "[remote rejected]",
    "! [rejected]",
    "pre-receive hook declined",
)
# Checked in order; the first reason with a matching fragment wins.
_PUSH_REJECTED_REASON_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (PUSH_REJECTED_EMAIL_PRIVACY, ("gh007", "email privacy restrictions")),
    (PUSH_REJECTED_PROTECTED_BRANCH, ("gh006", "protected branch")),
    (
        PUSH_REJECTED_FILE_TOO_LARGE,
        # GitHub also prints "warning: GH001" for large but accepted files, so
        # only the error variant may explain a rejection.
        ("error: gh001", "exceeds github's file size limit"),
    ),
    (PUSH_REJECTED_NON_FAST_FORWARD, ("non-fast-forward", "fetch first")),
)
# Rejections that integrating remote commits can never resolve.
_PUSH_REJECTED_FINAL_REASONS: frozenset[str] = frozenset(
    {
        PUSH_REJECTED_EMAIL_PRIVACY,
        PUSH_REJECTED_PROTECTED_BRANCH,
        PUSH_REJECTED_FILE_TOO_LARGE,
    }
)
_MISSING_REMOTE_REF = "couldn't find remote ref"


@dataclass
class GitStatus:
    """Represents the current git repository status."""

    branch: str = "unknown"
    dirty: bool = False
    changed_files: list[str] = field(default_factory=list)
    untracked_files: list[str] = field(default_factory=list)
    staged_files: list[str] = field(default_factory=list)
    last_commit_hash: str = ""
    last_commit_hash_short: str = ""
    last_commit_message: str = ""
    last_commit_author: str = ""
    last_commit_time: datetime | None = None
    ahead: int = 0
    behind: int = 0
    remote_configured: bool = False
    total_commits: int = 0
    has_upstream: bool = False


@dataclass
class CommitInfo:
    """Represents a single commit."""

    hash: str
    hash_short: str
    message: str
    author: str
    timestamp: datetime
    changed_files: list[str] = field(default_factory=list)


@dataclass
class PullResult:
    """Represents the result of a pull operation."""

    commits_pulled: int
    changed_files: list[str] = field(default_factory=list)


@dataclass
class RestoreFileChange:
    """Describe one tracked path changed by a restore."""

    status: str
    path: str
    old_path: str | None = None


@dataclass
class RestorePreview:
    """Describe the effect of restoring a historical commit."""

    source_head: str
    target: CommitInfo
    commits: list[CommitInfo] = field(default_factory=list)
    changed_files: list[RestoreFileChange] = field(default_factory=list)
    additions: int = 0
    deletions: int = 0
    binary_files: int = 0


@dataclass
class RestoreResult:
    """Describe a completed snapshot restore commit."""

    commit: CommitInfo
    target: CommitInfo
    commits_restored: int
    changed_files: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RepositoryMetrics:
    """On-disk size metrics of a repository's Git directory (all sizes in bytes)."""

    git_dir_size: int
    loose_objects: int
    loose_size: int
    packs: int
    pack_size: int
    garbage_files: int
    garbage_size: int


@dataclass(frozen=True)
class GarbageCollectionResult:
    """Repository metrics before and after a garbage collection run."""

    before: RepositoryMetrics
    after: RepositoryMetrics

    @property
    def freed_bytes(self) -> int:
        """Return how much the Git directory shrank, never negative."""
        return max(self.before.git_dir_size - self.after.git_dir_size, 0)


def parse_count_objects(output: str) -> dict[str, int]:
    """Parse ``git count-objects -v`` output into integer values.

    Git reports ``size``, ``size-pack`` and ``size-garbage`` in KiB; they are
    converted to bytes. Lines that are not ``key: integer`` pairs are ignored
    so unexpected output from future Git versions cannot break the metrics.
    """
    stats: dict[str, int] = {}
    for line in output.splitlines():
        key, separator, value = line.partition(":")
        if not separator:
            continue
        key = key.strip()
        try:
            number = int(value.strip())
        except ValueError:
            continue
        if number < 0:
            continue
        stats[key] = number * 1024 if key.startswith("size") else number
    return stats


def _is_readable_file(path: str) -> bool:
    """Return whether path is a regular file the current user can read."""
    return os.path.isfile(path) and os.access(path, os.R_OK)


def _directory_size(path: Path) -> int:
    """Return the apparent size of all files below a directory.

    Symlinks are neither followed nor counted, and files that disappear while
    walking (for example temporary files of a running Git command) are skipped.
    """
    total = 0
    for root, _directories, files in os.walk(path, followlinks=False):
        for filename in files:
            try:
                file_stat = os.lstat(os.path.join(root, filename))
            except OSError:
                continue
            if stat.S_ISREG(file_stat.st_mode):
                total += file_stat.st_size
    return total


@dataclass(frozen=True)
class _IndexLockState:
    """Describe the index lock without following symbolic links."""

    path: Path
    exists: bool
    age_seconds: float | None = None
    is_regular: bool = False
    is_symlink: bool = False
    stat_result: os.stat_result | None = field(default=None, repr=False)
    error: str | None = None


@dataclass
class _MergedSecrets:
    """What a merge or restore may have done to the plaintext secrets.

    A rollback puts back only what the operation itself changed, so a secret
    saved while it ran is kept.
    """

    # Plaintext secrets before the operation; None marks an absent file.
    backup: dict[str, bytes | None]
    # Paths Git changed in the working tree; None means any path may have.
    changed: set[str] | None = None
    # Content of each plaintext secret right after decrypting it.
    written: dict[str, bytes] = field(default_factory=dict)

    def touched(self, path: str) -> bool:
        """Return whether Git may have changed ``path``."""
        return self.changed is None or path in self.changed


class GitError(Exception):
    """Raised when a git operation fails."""


class RemoteAuthenticationError(GitError):
    """Raised when the remote rejects or cannot obtain credentials."""


class CommitSigningError(GitError):
    """Raised when commit signing is enabled but a commit cannot be signed."""


class CommitHookError(GitError):
    """Raised when one of the repository's own Git hooks rejects a commit (#88).

    Hooks are the user's: git-ha-ppens neither installs nor skips them. The
    commit is not created and the changes stay in the working tree.
    """

    def __init__(self, hook: str, output: str) -> None:
        """Initialize with the hook's name and its (redacted) output."""
        super().__init__(f"Git hook '{hook}' rejected the commit: {output}")
        self.hook = hook
        self.output = output


@dataclass(frozen=True)
class CommitHookFailure:
    """The last commit a Git hook rejected, kept until a commit succeeds."""

    hook: str
    output: str


_TRACE_FILE_PREFIX = "git-ha-ppens-trace-"


def failed_hook_from_trace(lines: Iterable[str]) -> str | None:
    """Return the first hook that exited non-zero in a Git trace2 event log.

    Git does not mark a failed commit as caused by a hook: the error output is
    whatever the hook printed. Git's trace2 event log records every hook it
    starts together with its exit code, which identifies the hook reliably.
    Only events of the traced Git process count. Git commands run by a hook
    write to the same log under a nested session ID and are skipped.
    """
    session: object = None
    hooks: dict[int, str] = {}
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if session is None:
            # The traced process writes its first event before it starts any
            # child, so the first line always belongs to it.
            session = event.get("sid")
        if event.get("sid") != session:
            continue
        child_id = event.get("child_id")
        if not isinstance(child_id, int):
            continue
        kind = event.get("event")
        if kind == "child_start" and event.get("child_class") == "hook":
            name = event.get("hook_name")
            if not isinstance(name, str) or not name:
                # Git before 2.36 only records the hook's path.
                argv = event.get("argv")
                name = (
                    os.path.basename(str(argv[0]))
                    if isinstance(argv, list) and argv
                    else "unknown"
                )
            hooks[child_id] = name
        elif kind == "child_exit" and child_id in hooks and event.get("code") != 0:
            return hooks[child_id]
    return None


def _create_trace_file() -> str | None:
    """Create an empty private file for a trace2 event log, or return None."""
    try:
        handle, path = tempfile.mkstemp(prefix=_TRACE_FILE_PREFIX, suffix=".json")
    except OSError:
        return None
    os.close(handle)
    return path


def _consume_trace_file(path: str, *, read: bool) -> str | None:
    """Delete a trace2 event log; if ``read``, return the hook that failed."""
    try:
        if not read:
            return None
        try:
            with open(path, encoding="utf-8", errors="replace") as trace:
                return failed_hook_from_trace(trace)
        except OSError:
            return None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def is_commit_signing_failure_message(message: str) -> bool:
    """Return whether a failed "git commit" was caused by its signature."""
    lowered = message.lower()
    return _COMMIT_OBJECT_WRITE_FAILED in lowered and any(
        marker in lowered for marker in _COMMIT_SIGNING_ERROR_MARKERS
    )


def parse_git_version(version_output: str) -> tuple[int, int] | None:
    """Return (major, minor) from "git --version" output, if recognizable."""
    match = _GIT_VERSION_PATTERN.search(version_output)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def is_remote_authentication_message(message: str) -> bool:
    """Return whether a Git error message describes an authentication failure."""
    lowered = message.lower()
    return any(marker in lowered for marker in _REMOTE_AUTH_ERROR_MARKERS) or (
        _REMOTE_PERMISSION_DENIED.search(lowered) is not None
    )


class RemotePushRejectedError(GitError):
    """Raised when the remote deterministically rejects a push."""

    def __init__(self, message: str, reason: str) -> None:
        """Store the classified rejection reason."""
        self.reason = reason
        super().__init__(message)


def classify_push_rejection(message: str) -> str | None:
    """Return why a push was rejected, or None if it was not rejected.

    Authentication failures take precedence and are never a push rejection.
    """
    if is_remote_authentication_message(message):
        return None
    lowered = message.lower()
    if not any(marker in lowered for marker in _PUSH_REJECTED_MARKERS):
        return None
    for reason, markers in _PUSH_REJECTED_REASON_MARKERS:
        if any(marker in lowered for marker in markers):
            return reason
    return PUSH_REJECTED_OTHER


class UnsafeRepositoryLayoutError(GitError):
    """Raised when an undeclared embedded Git repository is detected."""

    def __init__(self, paths: list[str]) -> None:
        """Store repository-relative paths for repair and diagnostics."""
        self.paths = sorted(set(paths))
        preview = ", ".join(self.paths[:5])
        if len(self.paths) > 5:
            preview = f"{preview}, and {len(self.paths) - 5} more"
        super().__init__(
            "Undeclared embedded Git repositories or Gitlinks detected: "
            f"{preview}"
        )


class IndexLockError(GitError):
    """Raised when an index lock blocks staging changes."""

    def __init__(
        self,
        message: str,
        *,
        lock_path: str,
        age_seconds: float | None,
        requires_repair: bool,
    ) -> None:
        """Store lock metadata used by the Home Assistant repair issue."""
        self.lock_path = lock_path
        self.age_seconds = age_seconds
        self.requires_repair = requires_repair
        super().__init__(message)


class PreDeployCheckError(GitError):
    """Raised when a pre-deploy check fails and remote changes are rolled back.

    Subclasses GitError so existing ``except GitError`` paths still handle it,
    while callers that want to react specifically can catch this first.
    """

    def __init__(self, errors: list[str]) -> None:
        """Store the individual check error messages."""
        self.errors = errors
        joined = "; ".join(errors) if errors else "unknown error"
        super().__init__(f"Pre-deploy check failed: {joined}")


_AGE_SECRET_KEY = re.compile(r"AGE-SECRET-KEY-1[0-9A-Z]{58}")
_AGE_RECIPIENT = re.compile(r"age1[0-9a-z]{58}")


class SecretsError(GitError):
    """Raised when a SOPS/age secrets operation fails during a Git operation.

    Wraps the underlying SopsError so every caller that already handles
    GitError (coordinator, commit/push services) reacts to secrets failures
    too, instead of letting them surface as unhandled exceptions.
    """


class IncomingSecretsError(SecretsError):
    """Raised when secrets that Git brought in cannot be decrypted.

    The merge or restore was rolled back. Retrying the same remote state
    fails the same way, for example while the configured key cannot decrypt
    sidecars encrypted after a key rotation on another instance.
    """


class TrackedPlaintextSecretError(SecretsError):
    """Raised when plaintext secret files are tracked while SOPS is enabled.

    .gitignore has no effect on tracked files, so committing would capture
    every later plaintext edit. Untracking is left to an explicit repair.
    """

    def __init__(self, paths: list[str]) -> None:
        """Initialize with the tracked plaintext secret paths."""
        self.paths = list(paths)
        super().__init__(
            "Refusing to commit: plaintext secret file(s) are tracked in Git "
            "while SOPS encryption is enabled: " + ", ".join(self.paths)
        )


class RestoreError(GitError):
    """Base error for snapshot restore operations."""


class InvalidRestoreTargetError(RestoreError):
    """Raised when a restore target is invalid or unsafe."""


class DirtyWorkingTreeError(RestoreError):
    """Raised when a restore is attempted with local changes."""


class StaleRestorePreviewError(RestoreError):
    """Raised when HEAD changed after the restore preview was created."""


class RestoreValidationError(RestoreError):
    """Raised when the restored snapshot fails Home Assistant validation."""

    def __init__(self, errors: list[str]) -> None:
        """Store validation errors."""
        self.errors = errors
        joined = "; ".join(errors) if errors else "unknown error"
        super().__init__(f"Restored configuration is invalid: {joined}")


class GitManager:
    """Manages git operations for the Home Assistant config directory."""

    def __init__(
        self,
        repo_path: str,
        git_user: str = "",
        git_email: str = "",
        *,
        signing_key_path: str | None = None,
        sops_manager: SopsManager | None = None,
    ) -> None:
        """Initialize the git manager.

        Args:
            signing_key_path: SSH key used to sign every commit this manager
                creates. None (the default) leaves Git's behavior untouched.
            sops_manager: Encrypts configured secret files before commits.
                None (the default) leaves Git's behavior untouched.
        """
        self._repo_path = repo_path
        self._git_user = git_user
        self._git_email = git_email
        self._signing_key_path = signing_key_path or None
        self._signing_failure: str | None = None
        self._hook_failure: CommitHookFailure | None = None
        self._sops_manager = sops_manager
        # Hash algorithm of the repository's objects, read once when needed
        self._object_format: str | None = None
        # Why SOPS last blocked a commit ("encrypt") or a pull ("decrypt");
        # empty while it works. Synced to a repair by the coordinator.
        self._secrets_failures: dict[str, str] = {}
        if sops_manager is not None:
            sops_manager.is_committed = self._is_in_history

    @property
    def repo_path(self) -> str:
        """Return the repository path."""
        return self._repo_path

    @property
    def signing_enabled(self) -> bool:
        """Return whether commits are signed with an SSH key."""
        return self._signing_key_path is not None

    @property
    def sops_enabled(self) -> bool:
        """Return whether configured secrets are encrypted with SOPS."""
        return self._sops_manager is not None

    @property
    def sops_manager(self) -> SopsManager | None:
        """Return the SOPS manager, or None without SOPS."""
        return self._sops_manager

    def is_plain_secret_path(self, path: str) -> bool:
        """Return whether a repo-relative path is a SOPS plaintext secret."""
        return (
            self._sops_manager is not None
            and self._sops_manager.is_plain_secret_path(path)
        )

    @property
    def signing_failure(self) -> str | None:
        """Return the last commit signing error until a commit succeeds."""
        return self._signing_failure

    @property
    def hook_failure(self) -> CommitHookFailure | None:
        """Return the last commit a Git hook rejected until a commit succeeds."""
        return self._hook_failure

    @property
    def secrets_failure(self) -> str | None:
        """Return why SOPS blocks commits or pulls, or None while it works."""
        if not self._secrets_failures:
            return None
        return "\n".join(
            self._secrets_failures[key]
            for key in ("encrypt", "decrypt")
            if key in self._secrets_failures
        )

    def _record_secrets_failure(self, kind: str, message: str | None) -> None:
        """Remember (or with None forget) a SOPS failure of one kind."""
        if message is None:
            self._secrets_failures.pop(kind, None)
        else:
            self._secrets_failures[kind] = message

    def record_signing_failure(self, message: str) -> None:
        """Remember a signing problem detected outside of "git commit"."""
        if self.signing_enabled:
            self._signing_failure = message

    def _git_config_env(self) -> dict[str, str]:
        """Return per-command Git configuration passed via the environment.

        Nothing is written to the repository's Git config, so the user's own
        Git commands keep their settings. Without commit signing this is
        exactly the configuration used before signing support existed.
        """
        entries = [("safe.directory", os.path.realpath(self._repo_path))]
        if self._signing_key_path is not None:
            entries.extend(
                (
                    ("gpg.format", "ssh"),
                    ("user.signingkey", self._signing_key_path),
                    ("commit.gpgsign", "true"),
                )
            )
        env = {"GIT_CONFIG_COUNT": str(len(entries))}
        for index, (key, value) in enumerate(entries):
            env[f"GIT_CONFIG_KEY_{index}"] = key
            env[f"GIT_CONFIG_VALUE_{index}"] = value
        return env

    async def get_repository_metrics(self) -> RepositoryMetrics:
        """Return on-disk size metrics for the repository's Git directory.

        Only read-only Git commands are used, so this is safe to call while
        another Git operation is running.
        """
        stats = parse_count_objects(await self._run_git("count-objects", "-v"))
        git_dir = Path(await self._run_git("rev-parse", "--absolute-git-dir"))
        git_dir_size = await asyncio.to_thread(_directory_size, git_dir)
        return RepositoryMetrics(
            git_dir_size=git_dir_size,
            loose_objects=stats.get("count", 0),
            loose_size=stats.get("size", 0),
            packs=stats.get("packs", 0),
            pack_size=stats.get("size-pack", 0),
            garbage_files=stats.get("garbage", 0),
            garbage_size=stats.get("size-garbage", 0),
        )

    async def garbage_collect(self) -> GarbageCollectionResult:
        """Run a standard, non-aggressive ``git gc``.

        Git's default expiry (``gc.pruneExpire``, two weeks) is deliberately
        kept: leftover temporary files and unreachable objects are only removed
        once they are old enough that no concurrent Git process can still be
        using them. Forcing ``--prune=now`` could corrupt the repository while
        an editor add-on or another tool writes to it, and ``--aggressive``
        only spends CPU and memory on delta compression without removing any
        leftovers. History is never rewritten.

        The caller must hold the integration's git lock.
        """
        before = await self.get_repository_metrics()
        _LOGGER.info("Starting Git garbage collection in %s", self._repo_path)
        await self._run_git("gc", "--quiet")
        after = await self.get_repository_metrics()
        _LOGGER.info(
            "Git garbage collection finished: %d bytes freed",
            max(before.git_dir_size - after.git_dir_size, 0),
        )
        return GarbageCollectionResult(before=before, after=after)

    def _with_merge_conflicts(self, message: str, stdout: str) -> str:
        """Append the conflicts a failed merge reported on stdout.

        Git prints merge conflicts to stdout, while the message comes from
        stderr whenever there is any, for example the fetch progress of a
        pull. Without these lines the error would not say what failed. The
        error classification above still sees only the original message.
        """
        conflicts = [
            line.strip()
            for line in stdout.splitlines()
            if line.startswith(("CONFLICT", "Automatic merge failed"))
        ]
        if not conflicts:
            return message
        return "\n".join([message, *(self._redact_text(line) for line in conflicts)])

    async def _run_git(
        self,
        *args: str,
        check: bool = True,
        capture_stderr: bool = True,
        extra_env: Mapping[str, str] | None = None,
    ) -> str:
        """Run a git command and return stdout.

        Args:
            *args: Git command arguments (without 'git' prefix).
            check: If True, raise GitError on non-zero exit code.
            capture_stderr: If True, capture stderr for error messages.
            extra_env: Environment overrides for this command.

        Returns:
            The stdout output of the command.

        Raises:
            GitError: If the command fails and check is True.
        """
        cmd = ["git", "-C", self._repo_path, *args]
        safe_cmd = " ".join(self._redact_text(part) for part in cmd)
        _LOGGER.debug("Running git command: %s", safe_cmd)

        is_commit = bool(args) and args[0] == "commit"
        # The repository's own hooks (pre-commit, commit-msg, ...) run for
        # every commit, as they always have. Git's trace2 log tells whether
        # one of them rejected it (#88); it only observes, nothing changes.
        trace_path = await asyncio.to_thread(_create_trace_file) if is_commit else None
        trace_env = {"GIT_TRACE2_EVENT": trace_path} if trace_path else {}
        failed_hook: str | None = None
        try:
            try:
                process = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE if capture_stderr else None,
                    env={
                        **os.environ,
                        "GIT_TERMINAL_PROMPT": "0",
                        "LC_ALL": "C",
                        **self._git_config_env(),
                        **trace_env,
                        **(extra_env or {}),
                    },
                )
                stdout_bytes, stderr_bytes = await process.communicate()
                stdout = stdout_bytes.decode("utf-8", errors="replace").rstrip()
                stderr = (
                    stderr_bytes.decode("utf-8", errors="replace").strip()
                    if stderr_bytes
                    else ""
                )
            except FileNotFoundError as err:
                raise GitError("Git is not installed or not found in PATH") from err
            except OSError as err:
                raise GitError(f"Failed to run git: {err}") from err
            if trace_path is not None:
                pending_trace, trace_path = trace_path, None
                failed_hook = await asyncio.to_thread(
                    _consume_trace_file,
                    pending_trace,
                    read=process.returncode != 0,
                )
        finally:
            if trace_path is not None:
                # Only reached when running Git failed or was cancelled.
                with contextlib.suppress(OSError):
                    os.unlink(trace_path)

        if check and process.returncode != 0:
            error_msg = stderr or stdout or f"Git command failed with code {process.returncode}"
            safe_error = self._redact_text(error_msg)
            _LOGGER.error("Git command failed: %s -> %s", safe_cmd, safe_error)
            # Checked first: the error text is whatever the hook printed, which
            # may look like a signing or authentication problem.
            if is_commit and failed_hook is not None:
                self._hook_failure = CommitHookFailure(failed_hook, safe_error)
                raise CommitHookError(failed_hook, safe_error)
            # Checked before authentication: an unreadable signing key reports
            # "Permission denied", which is not a remote credential problem.
            if (
                self.signing_enabled
                and args
                and args[0] == "commit"
                and is_commit_signing_failure_message(safe_error)
            ):
                self._signing_failure = safe_error
                raise CommitSigningError(safe_error)
            if is_remote_authentication_message(safe_error):
                raise RemoteAuthenticationError(safe_error)
            # "! [rejected]" is also printed by fetch and pull.
            if args and args[0] == "push":
                reason = classify_push_rejection(safe_error)
                if reason is not None:
                    raise RemotePushRejectedError(safe_error, reason)
            raise GitError(
                self._with_merge_conflicts(safe_error, stdout if stderr else "")
            )

        if (
            self.signing_enabled
            and args
            and args[0] == "commit"
            and process.returncode == 0
        ):
            self._signing_failure = None
        if is_commit and process.returncode == 0:
            self._hook_failure = None
        return stdout

    async def is_git_installed(self) -> bool:
        """Check if git is installed and available."""
        try:
            process = await asyncio.create_subprocess_exec(
                "git", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await process.communicate()
            return process.returncode == 0 and b"git version" in stdout
        except (FileNotFoundError, OSError):
            return False

    async def get_git_version(self) -> str:
        """Return the installed git version string."""
        try:
            process = await asyncio.create_subprocess_exec(
                "git", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await process.communicate()
            return stdout.decode("utf-8", errors="replace").strip()
        except (FileNotFoundError, OSError):
            return "not installed"

    async def is_repo_initialized(self) -> bool:
        """Check if the path is an initialized git repository."""
        try:
            result = await self._run_git(
                "rev-parse", "--is-inside-work-tree", check=False
            )
            return result == "true"
        except GitError:
            return False

    async def init_repo(self) -> None:
        """Initialize a git repository and configure user settings."""
        repo_path = Path(self._repo_path)
        if not repo_path.is_dir():
            raise GitError(f"Repository path does not exist: {self._repo_path}")

        if not await self.is_repo_initialized():
            await self._run_git("init")
            _LOGGER.info("Initialized git repository at %s", self._repo_path)

            # Verify .git was actually created
            git_dir = repo_path / ".git"
            if not git_dir.exists():
                raise GitError(
                    f"git init succeeded but .git directory was not created at "
                    f"{self._repo_path}. Check directory permissions and ownership."
                )

        # Configure user
        if self._git_user:
            await self._run_git("config", "user.name", self._git_user)
        if self._git_email:
            await self._run_git("config", "user.email", self._git_email)

        # Set default branch name for future inits
        await self._run_git("config", "init.defaultBranch", "main", check=False)

        # Normalize branch to "main" if repo has no commits yet (unborn HEAD)
        if not await self.has_commits():
            current_branch = await self._run_git(
                "rev-parse", "--abbrev-ref", "HEAD", check=False
            )
            if current_branch and current_branch != "main" and "fatal" not in current_branch:
                await self._run_git("branch", "-M", "main", check=False)
                _LOGGER.info("Renamed branch from %s to main", current_branch)

    async def get_remote_default_branch(self) -> str:
        """Return the branch that origin's HEAD points to.

        Returns an empty string when the remote is unreachable, empty, or does
        not advertise a symbolic HEAD. Callers must then keep their current
        branch instead of guessing.
        """
        output = await self._run_git(
            "ls-remote", "--symref", "origin", "HEAD", check=False
        )
        for line in output.splitlines():
            # Format: "ref: refs/heads/<name>\tHEAD"
            target, _, name = line.partition("\t")
            if name.strip() != "HEAD" or not target.startswith("ref: "):
                continue
            ref = target[len("ref: "):].strip()
            if not ref.startswith("refs/heads/"):
                continue
            branch = ref[len("refs/heads/"):]
            # The name comes from the remote, so only accept what Git itself
            # would accept as a local branch name.
            if not branch or branch.startswith("-"):
                return ""
            checked = await self._run_git(
                "check-ref-format", "--branch", branch, check=False
            )
            return branch if checked == branch else ""
        return ""

    async def align_unborn_branch_with_remote(self) -> str:
        """Use the remote default branch for a repository without commits.

        init_repo() names an unborn branch "main". When the configured remote
        already uses another default branch (for example "master"), the
        initial commit would otherwise create a second, unrelated "main"
        branch on the remote (#92).

        Only an unborn HEAD is changed. Repositories with history keep their
        branch, so existing installations are never moved to another branch.

        Returns:
            The new branch name, or an empty string if nothing was changed.
        """
        if await self.has_commits():
            return ""

        remote_branch = await self.get_remote_default_branch()
        if not remote_branch:
            return ""

        current_branch = await self._run_git(
            "symbolic-ref", "--quiet", "--short", "HEAD", check=False
        )
        if current_branch == remote_branch:
            return ""

        # symbolic-ref only repoints the unborn HEAD. There is no commit, so
        # no history or working tree file is touched.
        await self._run_git(
            "symbolic-ref", "HEAD", f"refs/heads/{remote_branch}"
        )
        _LOGGER.info(
            "Using remote default branch %s instead of %s",
            remote_branch,
            current_branch or "unknown",
        )
        return remote_branch

    async def has_commits(self) -> bool:
        """Check if the repository has any commits."""
        try:
            result = await self._run_git(
                "rev-parse", "--verify", "HEAD", check=False
            )
            return bool(result) and len(result) >= 40 and "fatal" not in result.lower()
        except GitError:
            return False

    async def get_head_sha(self) -> str:
        """Return the current HEAD commit SHA (empty string if unborn)."""
        result = await self._run_git(
            "rev-parse", "--verify", "HEAD", check=False
        )
        if result and len(result) >= 40 and "fatal" not in result.lower():
            return result
        return ""

    async def reset_hard(self, ref: str) -> None:
        """Hard-reset the working tree to the given ref (rollback)."""
        await self._run_git("reset", "--hard", ref)
        _LOGGER.info("Rolled back working tree to %s", ref[:8])

    @staticmethod
    def _find_nested_git_markers_sync(repo_path: Path) -> list[str]:
        """Find nested .git markers without following symbolic links."""
        found: list[str] = []

        def _walk(directory: Path, *, is_root: bool = False) -> None:
            try:
                entries = list(os.scandir(directory))
            except OSError as err:
                raise GitError(
                    "Could not inspect repository directory "
                    f"{directory}: {type(err).__name__}: {err}"
                ) from err

            if not is_root and any(entry.name == ".git" for entry in entries):
                found.append(directory.relative_to(repo_path).as_posix())
                return

            for entry in entries:
                if entry.name == ".git" or entry.is_symlink():
                    continue
                try:
                    is_directory = entry.is_dir(follow_symlinks=False)
                except OSError as err:
                    raise GitError(
                        "Could not inspect repository path "
                        f"{entry.path}: {type(err).__name__}: {err}"
                    ) from err
                if is_directory:
                    _walk(Path(entry.path))

        _walk(repo_path, is_root=True)
        return found

    async def _get_declared_submodule_paths(self) -> set[str]:
        """Return normalized paths declared by a regular .gitmodules file."""
        gitmodules_path = Path(self._repo_path) / ".gitmodules"
        try:
            gitmodules_stat = gitmodules_path.lstat()
        except FileNotFoundError:
            return set()
        except OSError as err:
            raise GitError(f"Could not inspect .gitmodules: {err}") from err

        if stat.S_ISLNK(gitmodules_stat.st_mode) or not stat.S_ISREG(
            gitmodules_stat.st_mode
        ):
            return set()

        output = await self._run_git(
            "config",
            "--file",
            ".gitmodules",
            "--get-regexp",
            r"^submodule\..*\.path$",
            check=False,
        )
        paths: set[str] = set()
        for line in output.splitlines():
            parts = line.split(maxsplit=1)
            if len(parts) != 2:
                continue
            raw_candidate = parts[1].strip().replace("\\", "/")
            candidate = raw_candidate.strip("/")
            path_parts = candidate.split("/")
            if (
                not candidate
                or raw_candidate.startswith("/")
                or any(part in ("", ".", "..") for part in path_parts)
            ):
                continue
            paths.add(candidate)
        return paths

    async def _get_tracked_gitlink_paths(self) -> set[str]:
        """Return paths currently stored in the index with mode 160000."""
        output = await self._run_git(
            "ls-files", "--stage", "-z", check=False
        )
        paths: set[str] = set()
        for record in output.split("\x00"):
            if not record or "\t" not in record:
                continue
            metadata, path = record.split("\t", 1)
            mode = metadata.split(maxsplit=1)[0]
            if mode == "160000" and path:
                paths.add(path)
        return paths

    async def _is_path_ignored(self, path: str) -> bool:
        """Return whether Git ignores a repository-relative path."""
        output = await self._run_git(
            "check-ignore", "--no-index", "--", path, check=False
        )
        return bool(output)

    async def get_unsafe_repository_paths(self) -> list[str]:
        """Return undeclared, unignored embedded repositories and Gitlinks."""
        repo_path = Path(self._repo_path)
        markers = await asyncio.to_thread(
            self._find_nested_git_markers_sync, repo_path
        )
        declared_submodules = await self._get_declared_submodule_paths()
        gitlinks = await self._get_tracked_gitlink_paths()
        allowed_submodules = declared_submodules & gitlinks

        unsafe = gitlinks - allowed_submodules
        for path in markers:
            if path in allowed_submodules or path in unsafe:
                continue
            if not await self._is_path_ignored(path):
                unsafe.add(path)
        return sorted(unsafe)

    async def assert_repository_layout_safe(self) -> None:
        """Block mutations when repository contents cannot be backed up safely."""
        unsafe_paths = await self.get_unsafe_repository_paths()
        if unsafe_paths:
            raise UnsafeRepositoryLayoutError(unsafe_paths)

    async def discard_changes(self) -> int:
        """Discard staged and unstaged changes to tracked files.

        Untracked files are intentionally preserved.

        Returns:
            Number of tracked files restored to HEAD.
        """
        await self.assert_repository_layout_safe()
        if not await self.has_commits():
            return 0

        changed_output = await self._run_git(
            "diff", "--name-only", "HEAD", check=False
        )
        changed_files = {
            path.strip() for path in changed_output.splitlines() if path.strip()
        }
        if not changed_files:
            return 0

        await self.reset_hard("HEAD")
        _LOGGER.info(
            "Discarded local changes in %d tracked file(s)",
            len(changed_files),
        )
        return len(changed_files)

    async def get_upstream_sha(self) -> str:
        """Return the upstream tracking branch SHA (empty string if none)."""
        result = await self._run_git(
            "rev-parse", "--verify", "@{u}", check=False
        )
        if result and len(result) >= 40 and "fatal" not in result.lower():
            return result
        return ""

    async def _has_upstream(self) -> bool:
        """Check if the current branch has an upstream tracking branch."""
        try:
            result = await self._run_git(
                "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}",
                check=False,
            )
            return bool(result) and "fatal" not in result.lower() and "error" not in result.lower()
        except GitError:
            return False

    async def is_remote_configured(self) -> bool:
        """Check if the remote 'origin' is configured with a valid URL."""
        try:
            result = await self._run_git(
                "remote", "get-url", "origin", check=False
            )
            return bool(result) and "fatal" not in result.lower() and "error" not in result.lower()
        except GitError:
            return False

    async def get_remote_url(self) -> str:
        """Return the configured remote URL (empty string if not set)."""
        try:
            result = await self._run_git(
                "remote", "get-url", "origin", check=False
            )
            if result and "fatal" not in result.lower() and "error" not in result.lower():
                return result
        except GitError:
            pass
        return ""

    async def get_status(self) -> GitStatus:
        """Get the complete repository status."""
        status = GitStatus()

        if not await self.is_repo_initialized():
            return status

        # Get current branch
        try:
            branch = await self._run_git(
                "rev-parse", "--abbrev-ref", "HEAD", check=False
            )
            status.branch = branch if branch and "fatal" not in branch else "unknown"
        except GitError:
            status.branch = "unknown"

        # Get changed/staged/untracked files
        try:
            porcelain = await self._run_git("status", "--porcelain")
            if porcelain:
                for line in porcelain.splitlines():
                    if len(line) < 4:
                        continue
                    index_status = line[0]
                    worktree_status = line[1]
                    filepath = line[3:]

                    if index_status == "?" and worktree_status == "?":
                        status.untracked_files.append(filepath)
                    elif index_status in "MADRC":
                        status.staged_files.append(filepath)
                    if worktree_status in "MD":
                        status.changed_files.append(filepath)

                status.dirty = True
            else:
                status.dirty = False
        except GitError:
            pass

        # Get last commit info
        try:
            log_format = await self._run_git(
                "log", "-1", "--format=%H%n%h%n%s%n%an%n%aI", check=False
            )
            if log_format and "fatal" not in log_format.lower():
                parts = log_format.splitlines()
                if len(parts) >= 5:
                    status.last_commit_hash = parts[0]
                    status.last_commit_hash_short = parts[1]
                    status.last_commit_message = parts[2]
                    status.last_commit_author = parts[3]
                    try:
                        status.last_commit_time = datetime.fromisoformat(parts[4])
                    except ValueError:
                        status.last_commit_time = None
        except GitError:
            pass

        # Get total commit count
        try:
            count_str = await self._run_git("rev-list", "--count", "HEAD", check=False)
            if count_str and "fatal" not in count_str.lower():
                status.total_commits = int(count_str)
        except (GitError, ValueError):
            status.total_commits = 0

        # Get ahead/behind remote
        try:
            status.has_upstream = await self._has_upstream()
            if status.has_upstream:
                status.remote_configured = True
                ab_output = await self._run_git(
                    "rev-list", "--left-right", "--count", "HEAD...@{u}",
                    check=False,
                )
                if ab_output and "fatal" not in ab_output.lower():
                    parts = ab_output.split()
                    if len(parts) == 2:
                        status.ahead = int(parts[0])
                        status.behind = int(parts[1])
            else:
                # No tracking branch — check if remote origin exists
                remotes = await self._run_git("remote", check=False)
                status.remote_configured = bool(remotes.strip())
                # Signal "not pushed" when remote exists but no tracking
                if status.remote_configured and status.total_commits > 0:
                    status.ahead = -1  # Convention: -1 = never pushed
        except (GitError, ValueError):
            pass

        return status

    @staticmethod
    def _is_index_lock_conflict(err: GitError) -> bool:
        """Return whether Git reported the stable index-lock conflict text."""
        message = str(err).casefold()
        return all(
            marker in message
            for marker in ("unable to create", "index.lock", "file exists")
        )

    async def _get_index_lock_path(self) -> Path:
        """Return Git's canonical index-lock path for this repository."""
        raw_path = await self._run_git(
            "rev-parse", "--git-path", "index.lock"
        )
        lock_path = Path(raw_path)
        if not lock_path.is_absolute():
            lock_path = Path(self._repo_path) / lock_path
        return Path(os.path.abspath(lock_path))

    @staticmethod
    def _inspect_index_lock_sync(lock_path: Path) -> _IndexLockState:
        """Inspect an index lock without following links."""
        try:
            lock_stat = lock_path.lstat()
        except FileNotFoundError:
            return _IndexLockState(path=lock_path, exists=False)
        except OSError as err:
            return _IndexLockState(
                path=lock_path,
                exists=True,
                error=f"{type(err).__name__}: {err}",
            )

        return _IndexLockState(
            path=lock_path,
            exists=True,
            age_seconds=time.time() - lock_stat.st_mtime,
            is_regular=stat.S_ISREG(lock_stat.st_mode),
            is_symlink=stat.S_ISLNK(lock_stat.st_mode),
            stat_result=lock_stat,
        )

    @staticmethod
    def _unlink_index_lock_sync(
        lock_path: Path, expected: os.stat_result
    ) -> None:
        """Remove the same lock file that was inspected moments earlier."""
        current = lock_path.lstat()
        expected_identity = (
            expected.st_dev,
            expected.st_ino,
            expected.st_mode,
            expected.st_size,
            expected.st_mtime_ns,
        )
        current_identity = (
            current.st_dev,
            current.st_ino,
            current.st_mode,
            current.st_size,
            current.st_mtime_ns,
        )
        if current_identity != expected_identity:
            raise FileExistsError("Git index lock changed during recovery")
        lock_path.unlink()

    async def is_index_lock_present(self) -> bool:
        """Return whether Git's index-lock path currently exists."""
        lock_path = await self._get_index_lock_path()
        state = await asyncio.to_thread(
            self._inspect_index_lock_sync, lock_path
        )
        # Fail safe: an inspection error must never dismiss an active repair.
        return state.exists or state.error is not None

    async def _retry_stage_after_index_lock(
        self,
        original_error: GitError,
        lock_path: Path,
        *,
        stale_lock_removed: bool,
    ) -> None:
        """Retry the idempotent stage operation exactly once."""
        try:
            await self._run_git("add", "-A")
        except GitError as retry_err:
            if not self._is_index_lock_conflict(retry_err):
                raise

            state = await asyncio.to_thread(
                self._inspect_index_lock_sync, lock_path
            )
            old_lock_remains = bool(
                state.exists
                and state.age_seconds is not None
                and state.age_seconds >= _STALE_INDEX_LOCK_SECONDS
            )
            reason = (
                "The stale Git index lock was removed, but staging is still "
                "blocked by an index lock."
                if stale_lock_removed
                else "The Git index lock reappeared before staging could retry."
            )
            raise IndexLockError(
                f"{retry_err}\n{reason}",
                lock_path=str(lock_path),
                age_seconds=state.age_seconds,
                requires_repair=(
                    stale_lock_removed
                    or old_lock_remains
                    or state.error is not None
                ),
            ) from original_error

    async def _recover_index_lock_and_retry(self, err: GitError) -> None:
        """Recover one stale regular index lock and retry staging once."""
        try:
            lock_path = await self._get_index_lock_path()
        except GitError as path_err:
            fallback_path = Path(self._repo_path) / ".git" / "index.lock"
            raise IndexLockError(
                f"{err}\nCould not resolve the Git index-lock path: {path_err}",
                lock_path=str(fallback_path),
                age_seconds=None,
                requires_repair=True,
            ) from err

        state = await asyncio.to_thread(
            self._inspect_index_lock_sync, lock_path
        )
        if state.error is not None:
            raise IndexLockError(
                f"{err}\nCould not inspect the Git index lock: {state.error}",
                lock_path=str(lock_path),
                age_seconds=None,
                requires_repair=True,
            ) from err

        if not state.exists:
            _LOGGER.warning(
                "Git index lock disappeared before recovery; retrying staging once"
            )
            await self._retry_stage_after_index_lock(
                err, lock_path, stale_lock_removed=False
            )
            return

        age_seconds = state.age_seconds
        if age_seconds is None or age_seconds < _STALE_INDEX_LOCK_SECONDS:
            raise IndexLockError(
                str(err),
                lock_path=str(lock_path),
                age_seconds=age_seconds,
                requires_repair=False,
            ) from err

        if state.is_symlink or not state.is_regular:
            kind = "a symbolic link" if state.is_symlink else "not a regular file"
            raise IndexLockError(
                f"{err}\nThe stale Git index lock is {kind} and was not removed.",
                lock_path=str(lock_path),
                age_seconds=age_seconds,
                requires_repair=True,
            ) from err

        expected = state.stat_result
        if expected is None:
            raise IndexLockError(
                f"{err}\nThe stale Git index lock could not be verified.",
                lock_path=str(lock_path),
                age_seconds=age_seconds,
                requires_repair=True,
            ) from err

        stale_lock_removed = False
        try:
            await asyncio.to_thread(
                self._unlink_index_lock_sync, lock_path, expected
            )
            stale_lock_removed = True
        except FileNotFoundError:
            # Another process removed the same stale lock; one retry is safe.
            pass
        except FileExistsError as unlink_err:
            raise IndexLockError(
                f"{err}\n{unlink_err}; the replacement lock was not removed.",
                lock_path=str(lock_path),
                age_seconds=age_seconds,
                requires_repair=False,
            ) from err
        except OSError as unlink_err:
            raise IndexLockError(
                f"{err}\nCould not remove the stale Git index lock: "
                f"{type(unlink_err).__name__}: {unlink_err}",
                lock_path=str(lock_path),
                age_seconds=age_seconds,
                requires_repair=True,
            ) from err

        if stale_lock_removed:
            _LOGGER.warning(
                "Removed stale Git index lock at %s (age: %.0f seconds); "
                "retrying staging once",
                lock_path,
                age_seconds,
            )
        else:
            _LOGGER.warning(
                "Stale Git index lock disappeared during recovery; "
                "retrying staging once"
            )

        await self._retry_stage_after_index_lock(
            err,
            lock_path,
            stale_lock_removed=stale_lock_removed,
        )

    async def _stage_all_with_index_lock_recovery(self) -> None:
        """Stage all changes and recover only the known stale-lock failure."""
        try:
            await self._run_git("add", "-A")
        except GitError as err:
            if not self._is_index_lock_conflict(err):
                raise
            await self._recover_index_lock_and_retry(err)

    async def get_tracked_plain_secrets(self) -> list[str]:
        """Return configured plaintext secret paths present in the Git index.

        Uses ``ls-files -z`` so paths Git would otherwise quote (non-ASCII,
        quotes, control characters) are returned verbatim. Symbolic links
        (mode 120000) are skipped: Git stores only the link target, never the
        content. SopsManager rejects a link whose target is not itself a
        configured secret.
        """
        if self._sops_manager is None:
            return []
        output = await self._run_git("ls-files", "-s", "-z")
        paths: set[str] = set()
        for entry in output.split("\x00"):
            # "<mode> <object> <stage>\t<path>"
            info, separator, path = entry.partition("\t")
            if not separator or info.startswith("120000 "):
                continue
            if self._sops_manager.is_plain_secret_path(path):
                paths.add(path)
        return sorted(paths)

    async def untrack_plain_secrets(self) -> list[str]:
        """Remove tracked plaintext secrets from the index, never from disk.

        Only the repair flow calls this. The old plaintext stays in Git
        history.
        """
        await self.assert_repository_layout_safe()
        tracked = await self.get_tracked_plain_secrets()
        await self._unstage_paths(tracked)
        if tracked:
            _LOGGER.warning(
                "Untracked %d plaintext secret file(s) from the Git index; "
                "files on disk were preserved, old content remains in history: %s",
                len(tracked),
                ", ".join(tracked),
            )
        return tracked

    async def _get_object_format(self) -> str:
        """Return the repository's object hash algorithm, "sha1" or "sha256".

        Git versions without SHA-256 support print the option back instead,
        and their repositories always use SHA-1.
        """
        if self._object_format is None:
            output = await self._run_git(
                "rev-parse", "--show-object-format", check=False
            )
            self._object_format = "sha256" if output.strip() == "sha256" else "sha1"
        return self._object_format

    async def _is_in_history(
        self, path: str, blob_ids: Mapping[str, str | None]
    ) -> bool:
        """Return whether HEAD's history holds a blob at ``path``.

        ``blob_ids`` holds the blob's object ID per hash algorithm; the one
        the repository uses is looked up. Without it the answer is False.
        """
        blob_id = blob_ids.get(await self._get_object_format())
        if not blob_id:
            return False
        commit = await self._run_git(
            "log", "-1", "-m", "--full-history", "--format=%H",
            f"--find-object={blob_id}", "HEAD", "--", path,
            check=False,
            extra_env={"GIT_LITERAL_PATHSPECS": "1"},
        )
        return bool(commit)

    async def _unstage_paths(self, paths: Sequence[str]) -> None:
        """Remove paths from the index in batches, keeping them on disk."""
        for offset in range(0, len(paths), 100):
            batch = paths[offset : offset + 100]
            await self._run_git("rm", "--cached", "-f", "-q", "--", *batch)

    async def _protect_sops_plaintext_secrets(
        self, *, skip_unencryptable: bool = False
    ) -> None:
        """Encrypt configured secrets and make sure their plaintext stays out.

        Args:
            skip_unencryptable: Leave a secret that SOPS refuses to encrypt,
                such as one holding a value that would change, at its last
                encrypted state instead of refusing the whole operation. Its
                plaintext stays ignored either way. Only for commits.

        Order matters: tracked plaintext secrets are refused before anything
        is written, so a refused commit leaves no sidecar or .gitignore change
        behind. Then changed secrets are encrypted, and every plaintext path
        must be ignored; a missing rule is added, and a path that a custom
        .gitignore re-includes refuses the commit.

        Raises:
            TrackedPlaintextSecretError: If a plaintext secret is tracked.
            SecretsError: If encryption fails or a path cannot be ignored.
        """
        if self._sops_manager is None:
            return

        tracked = await self.get_tracked_plain_secrets()
        if tracked:
            raise TrackedPlaintextSecretError(tracked)

        try:
            await self._protect_untracked_plaintext_secrets(skip_unencryptable)
        except TrackedPlaintextSecretError:
            raise
        except SecretsError as err:
            self._record_secrets_failure("encrypt", str(err))
            raise

    async def _protect_untracked_plaintext_secrets(
        self, skip_unencryptable: bool
    ) -> None:
        """Do the work of _protect_sops_plaintext_secrets() after its checks."""
        plain_paths = await self._encrypt_plain_secrets(
            skip_unencryptable=skip_unencryptable
        )

        unignored = [
            path for path in plain_paths if not await self._is_path_ignored(path)
        ]
        if not unignored:
            return

        await self.ensure_gitignore_patterns(
            {f"/{path}": path for path in unignored},
            comment=(
                "# SOPS-managed plaintext secrets (added by git-ha-ppens) "
                "- never commit these"
            ),
        )
        # The rules above may have created .gitignore after encryption ran
        # ensure_sops_gitignore(), which skips a missing file.
        try:
            await self._sops_manager.ensure_sops_gitignore()
        except OSError as err:
            raise SecretsError(f"Could not update .gitignore: {err}") from err
        remaining = [
            path for path in unignored if not await self._is_path_ignored(path)
        ]
        if remaining:
            raise SecretsError(
                "Refusing to commit: plaintext secret file(s) are still not "
                "covered by .gitignore after adding ignore rules: "
                + ", ".join(remaining)
                + ". Remove the .gitignore rule that re-includes them "
                "(a pattern starting with '!')."
            )

    async def _encrypt_plain_secrets(
        self, *, skip_unencryptable: bool = False
    ) -> list[str]:
        """Encrypt changed plain secrets and return every plain secret path.

        With ``skip_unencryptable``, a secret SOPS refuses to encrypt keeps
        its last sidecar and is reported as a failure instead of raising.

        A secret whose sidecar Git ignores, such as one inside an ignored
        custom_components/ directory, is not encrypted: its sidecar could
        never be committed. Its plaintext is still checked like any other.
        An existing sidecar is always kept up to date, even an ignored one:
        it may be tracked, and decrypting it must never bring back older
        content. Staging never adds an ignored sidecar that is not tracked.

        Raises:
            SecretsError: If a secret cannot be found or encrypted.
        """
        try:
            # Sidecars must be unignored before checking which ones Git ignores.
            await self._sops_manager.ensure_sops_gitignore()
            await self._sops_manager.adopt_changed_sidecars()
            plain_paths = await asyncio.to_thread(
                self._sops_manager.resolve_plain_secret_files
            )
            to_encrypt = []
            for path in plain_paths:
                enc_rel = self._sops_manager.get_encrypted_relative_path(path)
                if await asyncio.to_thread(
                    os.path.isfile, os.path.join(self._repo_path, enc_rel)
                ) or not await self._is_path_ignored(enc_rel):
                    to_encrypt.append(path)
            skipped: list[SopsError] | None = [] if skip_unencryptable else None
            await self._sops_manager.sync_secrets_to_encrypted(
                to_encrypt, skipped=skipped
            )
        except (SopsError, OSError) as err:
            raise SecretsError(f"Could not encrypt secrets: {err}") from err
        if skipped:
            self._record_secrets_failure(
                "encrypt",
                "Could not encrypt secrets; they keep their last encrypted "
                "version until this is fixed: "
                + "; ".join(str(err) for err in skipped),
            )
        else:
            self._record_secrets_failure("encrypt", None)
        return plain_paths

    async def _find_age_keys(self, *where: str) -> list[str]:
        """Return the files holding an age key that can decrypt these secrets.

        That is the configured key and every key whose recipient .sops.yaml
        names or ever named: a replaced key still opens the older secrets.

        Args:
            where: "--cached" for the index, or commits, whose results are
                prefixed with "<commit>:".

        Raises:
            SecretsError: If the search itself fails, so that a failed search
                never counts as "not found".
        """
        cached = ["--cached"] if where == ("--cached",) else []
        commits = [] if cached else list(where)
        try:
            process = await asyncio.create_subprocess_exec(
                "git", "-C", self._repo_path, "grep", *cached,
                "-a", "-o", "-z", "-E", _AGE_SECRET_KEY.pattern, *commits, "--",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "LC_ALL": "C", **self._git_config_env()},
            )
            stdout, stderr = await process.communicate()
        except OSError as err:
            raise SecretsError(f"Could not search for age keys: {err}") from err
        # "git grep" exits with 1 when nothing matches.
        if process.returncode not in (0, 1):
            raise SecretsError(
                "Could not search for age keys: "
                + stderr.decode("utf-8", errors="replace").strip()
            )
        matches = re.findall(
            rf"([^\0]+)\0({_AGE_SECRET_KEY.pattern})\n",
            stdout.decode("utf-8", errors="replace"),
        )
        if not matches:
            return []
        recipients = await self._get_own_recipients()
        own = []
        for name, key in matches:
            try:
                recipient = age_secret_to_recipient(key)
            except SopsError:
                # Not a key: it fails the checksum, as an example would.
                continue
            if key == self._sops_manager.age_key or recipient in recipients:
                own.append(name)
        return list(dict.fromkeys(own))

    async def _get_own_recipients(self) -> set[str]:
        """Return every age recipient .sops.yaml names or ever named."""
        history = ""
        if await self.has_commits():
            history = await self._run_git(
                "log", "--all", "-m", "-p", "--text", "--format=", "--",
                ".sops.yaml",
            )
        try:
            current = await asyncio.to_thread(
                Path(self._repo_path, ".sops.yaml").read_text,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError:
            current = ""
        except OSError as err:
            raise SecretsError(f"Could not read .sops.yaml: {err}") from err
        return set(_AGE_RECIPIENT.findall(f"{history}\n{current}"))

    async def _assert_age_key_not_outgoing(self) -> None:
        """Refuse a push of commits that hold an age key of these secrets.

        Raises:
            SecretsError: If an unpushed commit holds such a key.
        """
        commits = (
            await self._run_git(
                "log", "-m", "--text", "--format=%H", "-G", "AGE-SECRET-KEY-1",
                "HEAD", "--not", "--remotes=origin",
            )
        ).split()
        commits = list(dict.fromkeys(commits))
        for offset in range(0, len(commits), 100):
            found = await self._find_age_keys(*commits[offset : offset + 100])
            if not found:
                continue
            paths = sorted({name.partition(":")[2] for name in found})
            raise SecretsError(
                "Refusing to push: unpushed commits hold an age secret key in "
                + ", ".join(paths)
                + ". Remove those commits from the history."
            )

    async def _assert_no_secrets_staged(self) -> None:
        """Unstage secrets that staging added to the index.

        These are plaintext secrets and files holding an age key of theirs.

        ``_protect_sops_plaintext_secrets`` ensures no plaintext secret was in
        the index before staging, so removing any found here restores its
        previous index state. This covers secret files the earlier checks did
        not see, such as one created while staging.

        Raises:
            SecretsError: If a plaintext secret was staged, or the index holds
                an age key of these secrets.
        """
        staged = await self.get_tracked_plain_secrets()
        if not staged:
            with_key = await self._find_age_keys("--cached")
            if not with_key:
                return
            # Unlike a secret, such a file may be tracked already, and
            # "rm --cached" would stage its deletion.
            literal = {"GIT_LITERAL_PATHSPECS": "1"}
            if await self.has_commits():
                await self._run_git(
                    "reset", "-q", "--", *with_key, extra_env=literal
                )
            else:
                await self._unstage_paths(with_key)
            raise SecretsError(
                "Refusing to commit: an age secret key of these secrets is in "
                + ", ".join(with_key)
                + ". Add such files to .gitignore and remove tracked ones with "
                "'git rm --cached'. A key that was already pushed must be "
                "replaced."
            )
        await self._unstage_paths(staged)
        raise SecretsError(
            "Refusing to commit: plaintext secret file(s) were not ignored by "
            ".gitignore and have been unstaged again: " + ", ".join(staged)
            + ". Commit again to encrypt them, or check .gitignore for a "
            "rule that re-includes them."
        )

    async def has_unsynced_secrets(self) -> bool:
        """Return whether a secret changed that the next commit would encrypt.

        A secret whose encrypted copy Git ignores and that has none yet is
        never encrypted (see _encrypt_plain_secrets()), so it does not count;
        otherwise the periodic check would commit for it again and again.
        Without SOPS this is always False.
        """
        if self._sops_manager is None:
            return False
        for path in await self._sops_manager.unsynced_secrets():
            enc_rel = self._sops_manager.get_encrypted_relative_path(path)
            if await asyncio.to_thread(
                os.path.isfile, os.path.join(self._repo_path, enc_rel)
            ) or not await self._is_path_ignored(enc_rel):
                return True
        return False

    async def adopt_encrypted_secrets(self) -> None:
        """Decrypt sidecars that are newer than or missing from the plaintext.

        Run once when the entry is set up, so a fresh clone or a new
        instance gets its plaintext secrets back without waiting for the
        next commit. Nothing that exists is overwritten unless it is still
        the version that was last in sync. Without SOPS this does nothing.

        Raises:
            SecretsError: If a sidecar cannot be decrypted.
        """
        if self._sops_manager is None:
            return
        await self.assert_repository_layout_safe()
        try:
            await self._sops_manager.adopt_changed_sidecars()
        except (SopsError, OSError) as err:
            message = f"Could not decrypt secrets: {err}"
            self._record_secrets_failure("decrypt", message)
            raise SecretsError(message) from err

    async def commit_protected_secrets(
        self,
        message: str = "Auto: encrypt secrets before merging remote changes",
    ) -> bool:
        """Encrypt local secret edits and commit only the SOPS files.

        Used before a merge, where decrypting the merged sidecars would
        otherwise overwrite a plaintext edit that no commit holds yet, and
        after a key rotation. Only sidecars, .sops.yaml and .gitignore are
        committed; other changes stay as they are.

        Returns:
            True if a commit was created.

        Raises:
            TrackedPlaintextSecretError: If a plaintext secret is tracked.
            SecretsError: If SOPS fails or a plaintext secret would be staged.
        """
        await self._protect_sops_plaintext_secrets()
        try:
            pairs = await asyncio.to_thread(
                self._sops_manager.resolve_encrypted_secret_files
            )
        except (SopsError, OSError) as err:
            raise SecretsError(f"Could not find encrypted secrets: {err}") from err

        candidates = sorted(
            {enc_rel for enc_rel, _ in pairs} | {".sops.yaml", ".gitignore"}
        )
        literal = {"GIT_LITERAL_PATHSPECS": "1"}
        modified = await self._run_git(
            "diff", "--name-only", "--no-renames", "-z", "HEAD",
            "--", *candidates,
            extra_env=literal,
        )
        untracked = await self._run_git(
            "ls-files", "--others", "--exclude-standard", "-z",
            "--", *candidates,
            extra_env=literal,
        )
        changed = sorted(
            {path for path in f"{modified}\x00{untracked}".split("\x00") if path}
        )
        if not changed:
            return False

        # A tracked sidecar may sit in an ignored directory, and "git add"
        # refuses ignored paths, so tracked paths are staged with "-u".
        tracked = [path for path in modified.split("\x00") if path]
        new = [path for path in untracked.split("\x00") if path]
        if tracked:
            await self._run_git("add", "-u", "--", *tracked, extra_env=literal)
        if new:
            await self._run_git("add", "--", *new, extra_env=literal)
        await self._assert_no_secrets_staged()
        await self._run_git(
            "commit", "-m", message,
            "--", *changed,
            extra_env=literal,
        )
        return True

    async def _backup_plain_secrets(self) -> dict[str, bytes | None] | None:
        """Snapshot the plaintext secrets before a merge; None without SOPS.

        Raises:
            SecretsError: If a file cannot be backed up safely.
        """
        if self._sops_manager is None:
            return None
        # A tracked plaintext secret refuses the operation untouched.
        tracked = await self.get_tracked_plain_secrets()
        try:
            if not tracked:
                # Before the snapshot, so it does not count as a saved edit.
                await self._sops_manager.adopt_changed_sidecars()
            return await asyncio.to_thread(self._sops_manager.backup_plain_secrets)
        except (SopsError, OSError) as err:
            raise SecretsError(
                f"Could not back up secrets: {err}"
            ) from err

    def _read_plain_secret(self, plain_rel: str) -> bytes | None:
        """Return a plaintext secret's content, or None if it does not exist."""
        try:
            return (Path(self._repo_path) / plain_rel).read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            return None

    def _plain_secrets_changed_by_git(self, merged: _MergedSecrets) -> dict[str, bytes]:
        """Return the existing backed-up files Git changed and nothing decrypted."""
        changed: dict[str, bytes] = {}
        for plain_rel, content in merged.backup.items():
            if (
                content is None
                or plain_rel in merged.written
                or not merged.touched(plain_rel)
            ):
                continue
            try:
                if self._read_plain_secret(plain_rel) == content:
                    continue
            except OSError:
                pass
            changed[plain_rel] = content
        return changed

    def _sidecars_to_decrypt(
        self, pairs: Sequence[tuple[str, str]], merged: _MergedSecrets
    ) -> tuple[list[tuple[str, str]], list[str]]:
        """Return the sidecars to decrypt and the secrets saved meanwhile.

        A sidecar is decrypted if Git changed it or its plaintext is missing.
        A plaintext that differs from the backup although Git did not write
        it was saved while the operation ran; its sidecar is not decrypted.
        """
        selected: list[tuple[str, str]] = []
        saved: list[str] = []
        for enc_rel, plain_rel in pairs:
            current = self._read_plain_secret(plain_rel)
            if current is not None and not merged.touched(enc_rel):
                continue
            if (
                current is not None
                and current != merged.backup.get(plain_rel)
                and not merged.touched(plain_rel)
            ):
                saved.append(plain_rel)
                continue
            selected.append((enc_rel, plain_rel))
        return selected, saved

    def _plain_secrets_to_roll_back(
        self, merged: _MergedSecrets
    ) -> tuple[dict[str, bytes | None], list[str]]:
        """Split the backup into files to put back and files saved meanwhile.

        A file is put back if it is missing, Git may have changed it, or it
        still holds what decrypting wrote.
        """
        restore: dict[str, bytes | None] = {}
        saved: list[str] = []
        for plain_rel, content in merged.backup.items():
            try:
                current = self._read_plain_secret(plain_rel)
            except OSError:
                restore[plain_rel] = content
                continue
            if current == content:
                continue
            if (
                current is None
                or merged.touched(plain_rel)
                or merged.written.get(plain_rel) == current
            ):
                restore[plain_rel] = content
            else:
                saved.append(plain_rel)
        return restore, saved

    async def _paths_changed_since(
        self, old: str, new: str | None = None
    ) -> set[str] | None:
        """Return the paths that differ between ``old`` and ``new``.

        Without ``new`` the index is compared. None means ``old`` is unknown,
        so any path may have changed.
        """
        if not old:
            return None
        revisions = (old, new) if new else ("--cached", old)
        output = await self._run_git(
            "diff", "--name-only", "--no-renames", "-z", *revisions
        )
        return {path for path in output.split("\x00") if path}

    async def _paths_changed_by_failed_merge(self, old: str) -> set[str] | None:
        """Return the paths a failed merge from ``old`` may have changed.

        Without MERGE_HEAD the merge stopped before touching the working
        tree. None means the paths are unknown.
        """
        try:
            if not await self._run_git(
                "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False
            ):
                return set()
            return await self._paths_changed_since(old, "MERGE_HEAD")
        except GitError as err:
            _LOGGER.debug("Could not list the paths of the failed merge: %s", err)
            return None

    async def _track_merged_secrets(
        self, backup: dict[str, bytes | None], old: str, new: str | None = None
    ) -> _MergedSecrets:
        """Return what a merge or restore from ``old`` may change.

        The merged sidecars' new targets are added to the backup as absent:
        decrypting creates these files, so a rollback must remove them again.

        Raises:
            SecretsError: If the sidecars cannot be listed.
            GitError: If the changed paths cannot be listed.
        """
        try:
            pairs = await asyncio.to_thread(
                self._sops_manager.resolve_encrypted_secret_files
            )
        except (SopsError, OSError) as err:
            raise SecretsError(f"Could not find encrypted secrets: {err}") from err
        return _MergedSecrets(
            backup={**{plain_rel: None for _, plain_rel in pairs}, **backup},
            changed=await self._paths_changed_since(old, new),
        )

    async def _apply_merged_secrets(self, merged: _MergedSecrets) -> None:
        """Decrypt the sidecars a merge or restore changed, keeping local edits.

        Only a sidecar that Git changed, or whose plaintext is missing, is
        decrypted, so a secret saved while the operation ran is kept. If Git
        changed its sidecar as well, the operation fails instead of replacing
        either version. A merge deletes a plaintext secret that the remote
        stopped tracking and overwrites one that the remote tracks again;
        such a file gets its local content back unless it was decrypted. A
        file the merge added is kept.

        Raises:
            SecretsError: If decryption or the restore fails, or a secret was
                saved that the operation also changes.
        """
        try:
            pairs = await asyncio.to_thread(
                self._sops_manager.resolve_encrypted_secret_files
            )
            selected, saved = await asyncio.to_thread(
                self._sidecars_to_decrypt, pairs, merged
            )
            if saved:
                raise SecretsError(
                    "Kept secret file(s) saved while this operation ran, "
                    "because the operation also changes them: "
                    + ", ".join(saved)
                    + ". It was rolled back so neither change is lost; "
                    "resolve the conflict before syncing again."
                )
            try:
                await self._sops_manager.sync_encrypted_to_secrets(
                    selected, merged.written
                )
            except SopsError as err:
                message = f"Could not decrypt secrets: {err}"
                self._record_secrets_failure("decrypt", message)
                raise IncomingSecretsError(message) from err
            self._record_secrets_failure("decrypt", None)
            changed = await asyncio.to_thread(
                self._plain_secrets_changed_by_git, merged
            )
            if changed:
                _LOGGER.warning(
                    "Restoring the local content of plaintext secret file(s) "
                    "that were changed without a sidecar: %s",
                    ", ".join(changed),
                )
                await asyncio.to_thread(
                    self._sops_manager.restore_plain_secrets_backup, changed
                )
        except (SopsError, OSError) as err:
            raise SecretsError(
                f"Could not decrypt secrets: {err}"
            ) from err

    async def _roll_back_merged_secrets(
        self,
        head: str,
        merged: _MergedSecrets,
        sync_state: dict[str, dict[str, str | None]],
    ) -> None:
        """Undo a merge, then put back the plaintext secrets from before it.

        Git goes first because resetting can delete or overwrite plaintext
        files. Failures are logged and never replace the error that caused
        the rollback.

        Args:
            head: HEAD before the merge.
            merged: What the merge may have changed.
        """
        try:
            if await self._run_git(
                "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False
            ):
                await self._run_git("merge", "--abort", check=False)
            if head and await self.get_head_sha() != head:
                # --keep leaves edits to files the merge did not touch.
                await self._run_git("reset", "--keep", head)
        except GitError as err:
            _LOGGER.error("Could not roll back the merge to %s: %s", head[:8], err)
        await self._restore_plain_secrets_after_failure(merged, sync_state)

    def _sync_state(self) -> dict[str, dict[str, str | None]] | None:
        """Snapshot the sync base right before Git changes files."""
        if self._sops_manager is None:
            return None
        return self._sops_manager.sync_state()

    async def _restore_plain_secrets_after_failure(
        self,
        merged: _MergedSecrets,
        sync_state: dict[str, dict[str, str | None]],
    ) -> None:
        """Put back what the operation changed; log instead of raising.

        A secret saved while the operation ran is kept. The sync base goes
        back too: if Git could not be reset, the merged sidecars then count as
        newer than the restored plaintext instead of the other way round.
        """
        await self._sops_manager.restore_sync_state(sync_state)
        try:
            restore, saved = await asyncio.to_thread(
                self._plain_secrets_to_roll_back, merged
            )
            if saved:
                _LOGGER.warning(
                    "Kept plaintext secret file(s) saved during the failed "
                    "merge or restore: %s",
                    ", ".join(saved),
                )
            if restore:
                await asyncio.to_thread(
                    self._sops_manager.restore_plain_secrets_backup, restore
                )
        except SopsError as err:
            _LOGGER.error(
                "Could not restore plaintext secret files after a failed "
                "merge or restore. Their previous content may be lost; "
                "restore them from a backup: %s",
                err,
            )

    async def commit(self, message: str | None = None) -> CommitInfo | None:
        """Stage all changes and create a commit.

        With SOPS enabled, secrets are encrypted first and a plaintext secret
        never reaches the commit.

        Args:
            message: Commit message. If None, auto-generates one.

        Returns:
            CommitInfo for the new commit, or None if nothing to commit.

        Raises:
            TrackedPlaintextSecretError: If a plaintext secret is tracked.
            SecretsError: If SOPS fails or a plaintext secret would be staged.
        """
        await self.assert_repository_layout_safe()
        # A secret SOPS refuses keeps its last sidecar instead of holding back
        # every other change; the coordinator raises a repair for it.
        await self._protect_sops_plaintext_secrets(skip_unencryptable=True)

        # Check for changes
        porcelain = await self._run_git("status", "--porcelain")
        if not porcelain:
            _LOGGER.debug("Nothing to commit")
            return None

        # Auto-generate message if not provided
        if not message:
            message = self._generate_commit_message(porcelain)

        # Stage all changes (respecting .gitignore)
        await self._stage_all_with_index_lock_recovery()
        if self._sops_manager is not None:
            await self._assert_no_secrets_staged()
        changed_files_output = await self._run_git(
            "diff", "--cached", "--name-only"
        )
        changed_files = sorted(
            path.strip()
            for path in changed_files_output.splitlines()
            if path.strip()
        )

        # Commit
        await self._run_git("commit", "-m", message)

        # Get the commit info
        log_output = await self._run_git(
            "log", "-1", "--format=%H%n%h%n%s%n%an%n%aI"
        )
        parts = log_output.splitlines()
        if len(parts) >= 5:
            try:
                timestamp = datetime.fromisoformat(parts[4])
            except ValueError:
                timestamp = datetime.now(tz=timezone.utc)

            commit_info = CommitInfo(
                hash=parts[0],
                hash_short=parts[1],
                message=parts[2],
                author=parts[3],
                timestamp=timestamp,
                changed_files=changed_files,
            )
            _LOGGER.info("Created commit %s: %s", commit_info.hash_short, message)
            return commit_info

        return None

    def _generate_commit_message(self, porcelain_output: str) -> str:
        """Generate a commit message from porcelain status output."""
        files: list[str] = []
        for line in porcelain_output.splitlines():
            if len(line) >= 4:
                filepath = line[3:].strip()
                filename = Path(filepath).name
                if filename and filename not in files:
                    files.append(filename)

        if not files:
            return "Auto: configuration updated"

        if len(files) <= 3:
            return f"Auto: {', '.join(files)} changed"

        return f"Auto: {len(files)} files changed"

    def _merge_commit_args(self) -> tuple[str, ...]:
        """Return extra merge options needed for signed merge commits.

        With signing, the merge stops before committing so the merge commit is
        created by a separate, classifiable "git commit". If that signature
        fails, MERGE_HEAD reliably exists and "merge --abort" restores the
        previous state on every Git version. Without signing nothing changes.
        Fast-forward merges are unaffected by --no-commit.
        """
        return ("--no-commit",) if self.signing_enabled else ()

    async def _commit_pending_merge(self) -> None:
        """Create the signed merge commit left pending by --no-commit.

        Raises:
            CommitSigningError: If the merge commit cannot be signed. The
                merge is aborted first, so no unsigned or half-merged state
                remains in the working tree.
            CommitHookError: If a Git hook rejects the merge commit. The
                merge is aborted the same way.
        """
        if not self.signing_enabled:
            return
        merge_head = await self._run_git(
            "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False
        )
        if not merge_head:
            return
        try:
            await self._run_git("commit", "--no-edit")
        except (CommitSigningError, CommitHookError):
            await self._run_git("merge", "--abort", check=False)
            raise

    async def push(
        self,
        *,
        validate: Callable[[], Awaitable[list[str]]] | None,
    ) -> int:
        """Push commits to the configured remote.

        Handles multiple scenarios robustly:
        1. Normal push (fast-forward)
        2. Divergent histories (remote initialized with README)
        3. First push (no upstream tracking branch)

        Any fallback merge that imports remote commits is validated before the
        merged history is pushed. A failed validation restores the exact local
        state from before the merge and leaves the remote untouched.

        With SOPS enabled, local secret edits are encrypted and committed
        before a fallback merge, and the sidecars it changed are decrypted. A
        failure after the merge rolls back HEAD and the plaintext secrets. A
        secret saved during the merge is kept; if the merge changes it too,
        the push fails with SecretsError.

        Args:
            validate: Optional async callback run after a fallback merge. It
                returns a list of error messages; if non-empty, the merge is
                rolled back and PreDeployCheckError is raised.

        Returns:
            Number of commits that were pushed.

        Raises:
            PreDeployCheckError: If a fallback merge fails validation.
            RemotePushRejectedError: If the remote rejects the push and the
                fallback cannot resolve it.
            SecretsError: If SOPS fails during the fallback merge.
            GitError: If the push or fallback merge fails.
        """
        await self.assert_repository_layout_safe()

        # Pre-check: verify remote is configured before attempting any push
        if not await self.is_remote_configured():
            raise GitError(
                "Remote 'origin' is not configured. "
                "Please set a valid remote URL in the integration options "
                "(Settings → Devices & Services → git-ha-ppens → Configure)."
            )

        if self._sops_manager is not None and await self.has_commits():
            await self._assert_age_key_not_outgoing()

        branch = await self._run_git("rev-parse", "--abbrev-ref", "HEAD")
        has_upstream = await self._has_upstream()

        # Count commits to push
        ahead = 0
        if has_upstream:
            try:
                ab_output = await self._run_git(
                    "rev-list", "--left-right", "--count", "HEAD...@{u}",
                    check=False,
                )
                if ab_output and "fatal" not in ab_output.lower():
                    ahead = int(ab_output.split()[0])
            except (GitError, ValueError, IndexError):
                pass
        else:
            # No upstream — all local commits need pushing
            try:
                count_str = await self._run_git(
                    "rev-list", "--count", "HEAD", check=False
                )
                if count_str and "fatal" not in count_str.lower():
                    ahead = int(count_str)
            except (GitError, ValueError):
                ahead = 0

        rejection: RemotePushRejectedError | None = None

        # === ATTEMPT 1: Normal push ===
        try:
            await self._run_git("push", "-u", "origin", branch)
            _LOGGER.info("Push successful: %d commit(s) to origin/%s", ahead, branch)
            return ahead
        except GitError as err:
            error_lower = str(err).lower()
            _LOGGER.warning("Push attempt 1 failed: %s", err)

            if isinstance(err, RemotePushRejectedError):
                # Merging cannot satisfy a server-side policy, and a failing
                # fallback would only hide the actual reason.
                if err.reason in _PUSH_REJECTED_FINAL_REASONS:
                    raise
                rejection = err

            # Check if it's a permission/auth/config error — don't retry these
            if any(keyword in error_lower for keyword in [
                "permission denied",
                "403",
                "401",
                "authentication",
                "could not read username",
                "invalid credentials",
                "authorization failed",
                "does not appear to be a git repository",
                "could not read from remote repository",
                "repository not found",
            ]):
                _LOGGER.error(
                    "Push failed due to authentication/permission/configuration error. "
                    "Check: 1) Remote URL is correct, "
                    "2) Repository exists on GitHub, "
                    "3) PAT has 'repo' scope. Error: %s",
                    err,
                )
                raise

            # For any other error (divergent history, rejected, etc.), try to resolve
            _LOGGER.info("Attempting to resolve push conflict...")

        # === ATTEMPT 2: Fetch + merge with allow-unrelated-histories ===
        try:
            # First try to fetch remote state
            try:
                await self._run_git("fetch", "origin", branch)
            except GitError as fetch_err:
                # Without a remote branch there is nothing to integrate, so
                # the original rejection is the relevant error.
                if (
                    rejection is not None
                    and _MISSING_REMOTE_REF in str(fetch_err).lower()
                ):
                    raise rejection from fetch_err
                raise

            # Capture HEAD after fetching but before any merge changes the
            # working tree. Fetch itself only updates remote-tracking refs.
            pre_merge_head = await self.get_head_sha()

            # Check if remote branch exists and has commits
            remote_ref = f"origin/{branch}"
            remote_exists = await self._run_git(
                "rev-parse", "--verify", remote_ref, check=False
            )
            has_remote_commits = (
                bool(remote_exists)
                and len(remote_exists) >= 40
                and "fatal" not in remote_exists.lower()
            )

            plain_secrets_backup: dict[str, bytes | None] | None = None
            if has_remote_commits and self._sops_manager is not None:
                # Snapshot first: a secret saved after the encryption below
                # then differs from the snapshot and counts as saved during
                # the merge.
                plain_secrets_backup = await self._backup_plain_secrets()
                if await self.commit_protected_secrets():
                    ahead += 1
                    pre_merge_head = await self.get_head_sha()

            rollback = (
                _MergedSecrets(plain_secrets_backup)
                if plain_secrets_backup is not None
                else None
            )
            sync_state = self._sync_state()
            try:
                if has_remote_commits:
                    # Remote has commits — merge allowing unrelated histories
                    _LOGGER.info(
                        "Remote has existing commits — merging with allow-unrelated-histories"
                    )
                    try:
                        await self._run_git(
                            "merge", "--allow-unrelated-histories", "--no-edit",
                            *self._merge_commit_args(),
                            remote_ref,
                        )
                        await self._commit_pending_merge()
                    except GitError as conflict_err:
                        if rollback is not None:
                            rollback.changed = (
                                await self._paths_changed_by_failed_merge(
                                    pre_merge_head
                                )
                            )
                        # A signing or hook failure is not a rejection: the
                        # merge commit itself could not be created.
                        if (
                            isinstance(
                                conflict_err, (CommitSigningError, CommitHookError)
                            )
                            or rejection is None
                        ):
                            raise
                        # The push stays rejected until the user resolves this.
                        raise RemotePushRejectedError(
                            f"{conflict_err}\n{rejection}", rejection.reason
                        ) from conflict_err
                # else: remote branch is empty, straight push should work

                # Only validate when this fallback actually imported remote
                # commits. A normal fast-forward push never reaches this path.
                post_merge_head = await self.get_head_sha()
                if (
                    plain_secrets_backup is not None
                    and post_merge_head != pre_merge_head
                ):
                    rollback = await self._track_merged_secrets(
                        plain_secrets_backup, pre_merge_head, post_merge_head
                    )
                    await self._apply_merged_secrets(rollback)
                if (
                    validate is not None
                    and pre_merge_head
                    and post_merge_head != pre_merge_head
                ):
                    errors = await validate()
                    if errors:
                        _LOGGER.warning(
                            "Pre-deploy check failed after push fallback merge; "
                            "rolling back to %s",
                            pre_merge_head[:8],
                        )
                        await self.reset_hard(pre_merge_head)
                        raise PreDeployCheckError(errors)
            except BaseException:
                if rollback is not None:
                    await asyncio.shield(
                        self._roll_back_merged_secrets(
                            pre_merge_head, rollback, sync_state
                        )
                    )
                raise

            # Retry push
            await self._run_git("push", "-u", "origin", branch)
            _LOGGER.info(
                "Push successful after merge: %d commit(s) to origin/%s",
                ahead, branch,
            )
            return ahead

        except PreDeployCheckError:
            raise
        except GitError as merge_err:
            merge_error_lower = str(merge_err).lower()
            _LOGGER.warning("Push attempt 2 (merge) failed: %s", merge_err)

            # Restore the pre-merge worktree after a conflict. Never overwrite
            # remote history to make a rejected push succeed.
            if "conflict" in merge_error_lower or "merge" in merge_error_lower:
                _LOGGER.warning("Merge conflict detected, aborting merge...")
                await self._run_git("merge", "--abort", check=False)
            raise

    async def fetch(self) -> None:
        """Fetch from the configured remote without merging.

        Raises:
            GitError: If remote is not configured or fetch fails.
        """
        if not await self.is_remote_configured():
            raise GitError(
                "Remote 'origin' is not configured."
            )

        branch = await self._run_git("rev-parse", "--abbrev-ref", "HEAD")
        await self._run_git("fetch", "origin", branch)
        _LOGGER.debug("Fetched from origin/%s", branch)

    async def pull(
        self,
        backup: bool = True,
        validate: Callable[[], Awaitable[list[str]]] | None = None,
    ) -> PullResult:
        """Pull from the configured remote.

        Args:
            backup: If True, create a backup commit of uncommitted changes first.
            validate: Optional async callback run after merging new commits. It
                returns a list of error messages; if non-empty, the pull is
                rolled back to the pre-pull state and PreDeployCheckError is
                raised.

        Returns:
            Pull result containing the number of commits and changed files.

        With SOPS enabled, the sidecars the merge changed are decrypted. If
        anything fails after the merge, HEAD and the plaintext secrets are
        both rolled back. A secret saved during the pull is kept; if the merge
        changes it too, the pull fails with SecretsError.
        Such a rollback keeps uncommitted edits to files the merge did not
        change. As without SOPS, a failed validation with backup=False
        hard-resets and so discards them; plaintext secret edits are restored.

        Raises:
            PreDeployCheckError: If validation fails (after rolling back).
            TrackedPlaintextSecretError: If backup is True and a plaintext
                secret is tracked.
            SecretsError: If SOPS fails (after rolling back).
            GitError: If the pull itself fails.
        """
        await self.assert_repository_layout_safe()

        # Pre-check: verify remote is configured
        if not await self.is_remote_configured():
            raise GitError(
                "Remote 'origin' is not configured. "
                "Please set a valid remote URL in the integration options "
                "(Settings → Devices & Services → git-ha-ppens → Configure)."
            )

        # Backup uncommitted changes before pull. Secret edits are encrypted
        # first, so the backup commit holds them and decrypting the merged
        # sidecars cannot overwrite them. The plaintext snapshot comes first
        # in both branches: a secret saved after the encryption then differs
        # from it and counts as saved during the pull.
        plain_secrets_backup = await self._backup_plain_secrets()
        if backup:
            await self._protect_sops_plaintext_secrets()
            porcelain = await self._run_git("status", "--porcelain")
            if porcelain:
                await self._run_git("add", "-A")
                if self._sops_manager is not None:
                    await self._assert_no_secrets_staged()
                await self._run_git(
                    "commit", "-m",
                    "Backup: auto-saved before pull"
                )
                _LOGGER.info("Created backup commit before pull")
        elif self._sops_manager is not None:
            # Without a backup commit the edit lives in the sidecar: Git
            # refuses a merge that would overwrite it, or decrypting the
            # merged sidecar brings it back.
            await self._encrypt_plain_secrets()

        # Get commit count before pull
        try:
            count_before = int(
                await self._run_git("rev-list", "--count", "HEAD")
            )
        except (GitError, ValueError):
            count_before = 0

        # Capture HEAD right before the merge so a rollback restores this exact
        # state (including the backup commit above) and only discards the merge.
        pre_pull_head = await self.get_head_sha()

        branch = await self._run_git("rev-parse", "--abbrev-ref", "HEAD")
        # Plaintext secrets are put back only if the merge or the decryption
        # may have changed them. A pull that failed before merging, such as
        # one that could not reach the remote, leaves them alone.
        rollback: _MergedSecrets | None = None
        sync_state = self._sync_state()
        try:
            try:
                # Select merge semantics explicitly. Modern Git refuses divergent
                # pulls when neither a repository nor global preference is set.
                # Keep the integration deterministic without persisting a setting
                # that would also affect the user's own Git commands.
                await self._run_git(
                    "pull",
                    "--no-rebase",
                    "--no-edit",
                    *self._merge_commit_args(),
                    "origin",
                    branch,
                )
                await self._commit_pending_merge()
            except GitError:
                # A failed merge can leave MERGE_HEAD, conflict markers, and an
                # unmerged index behind. Abort best-effort before surfacing the
                # original pull error; for failures before a merge this is a no-op.
                if plain_secrets_backup is not None and await self._run_git(
                    "rev-parse", "-q", "--verify", "MERGE_HEAD", check=False
                ):
                    rollback = _MergedSecrets(
                        plain_secrets_backup,
                        await self._paths_changed_by_failed_merge(pre_pull_head),
                    )
                await self._run_git("merge", "--abort", check=False)
                raise

            # Count new commits
            try:
                count_after = int(
                    await self._run_git("rev-list", "--count", "HEAD")
                )
                pulled = count_after - count_before
            except (GitError, ValueError):
                pulled = 0

            if plain_secrets_backup is not None and (
                pulled > 0 or await self.get_head_sha() != pre_pull_head
            ):
                rollback = _MergedSecrets(plain_secrets_backup)
                rollback = await self._track_merged_secrets(
                    plain_secrets_backup, pre_pull_head, "HEAD"
                )
                await self._apply_merged_secrets(rollback)

            # Pre-deploy gate: validate the merged result before keeping it.
            if validate is not None and pulled > 0 and pre_pull_head:
                errors = await validate()
                if errors:
                    _LOGGER.warning(
                        "Pre-deploy check failed after pull; rolling back to %s",
                        pre_pull_head[:8],
                    )
                    await self.reset_hard(pre_pull_head)
                    raise PreDeployCheckError(errors)
        except BaseException:
            if rollback is not None:
                await asyncio.shield(
                    self._roll_back_merged_secrets(
                        pre_pull_head, rollback, sync_state
                    )
                )
            raise

        changed_files: list[str] = []
        if pre_pull_head:
            changed_files_output = await self._run_git(
                "diff",
                "--name-only",
                pre_pull_head,
                "HEAD",
            )
            changed_files = sorted(
                path.strip()
                for path in changed_files_output.splitlines()
                if path.strip()
            )

        if self._sops_manager is not None:
            self._record_secrets_failure("decrypt", None)
        _LOGGER.info("Pulled %d commit(s) from origin/%s", pulled, branch)
        return PullResult(
            commits_pulled=pulled,
            changed_files=changed_files,
        )

    async def _get_commit_info(self, commit: str) -> CommitInfo:
        """Return metadata for one already validated commit SHA."""
        output = await self._run_git(
            "show",
            "-s",
            "--format=%H%x00%h%x00%s%x00%an%x00%aI",
            commit,
        )
        parts = output.split("\x00")
        if len(parts) != 5:
            raise GitError(f"Could not read commit metadata for {commit[:8]}")
        try:
            timestamp = datetime.fromisoformat(parts[4])
        except ValueError as err:
            raise GitError(
                f"Could not parse commit timestamp for {commit[:8]}"
            ) from err
        return CommitInfo(
            hash=parts[0],
            hash_short=parts[1],
            message=parts[2],
            author=parts[3],
            timestamp=timestamp,
        )

    async def resolve_restore_target(self, commit_ref: str) -> CommitInfo:
        """Resolve and validate a historical commit on the current branch."""
        normalized_ref = commit_ref.strip()
        if re.fullmatch(r"[0-9a-fA-F]{7,40}", normalized_ref) is None:
            raise InvalidRestoreTargetError(
                "Enter a commit SHA containing 7 to 40 hexadecimal characters"
            )

        resolved = await self._run_git(
            "rev-parse",
            "--verify",
            f"{normalized_ref}^{{commit}}",
            check=False,
        )
        if re.fullmatch(r"[0-9a-f]{40}", resolved) is None:
            raise InvalidRestoreTargetError(
                "The selected commit could not be found or is ambiguous"
            )

        head = await self.get_head_sha()
        if not head:
            raise InvalidRestoreTargetError("The repository has no commits")
        if resolved == head:
            raise InvalidRestoreTargetError(
                "The current commit cannot be restored because it is already active"
            )

        merge_base = await self._run_git(
            "merge-base", resolved, head, check=False
        )
        if merge_base != resolved:
            raise InvalidRestoreTargetError(
                "The selected commit is not an ancestor of the current branch"
            )
        return await self._get_commit_info(resolved)

    async def is_worktree_clean(self) -> bool:
        """Return whether tracked, staged, and untracked files are clean."""
        return not bool(await self._run_git("status", "--porcelain"))

    async def _get_restore_commits(
        self, target_hash: str, source_head: str
    ) -> list[CommitInfo]:
        """Return commits newer than the restore target."""
        output = await self._run_git(
            "log",
            "--format=%H%x00%h%x00%s%x00%an%x00%aI%x00",
            f"{target_hash}..{source_head}",
        )
        fields = output.rstrip("\x00\n").split("\x00") if output else []
        commits: list[CommitInfo] = []
        for index in range(0, len(fields), 5):
            parts = fields[index : index + 5]
            if len(parts) != 5:
                raise GitError("Could not parse restore commit history")
            try:
                timestamp = datetime.fromisoformat(parts[4].strip())
            except ValueError as err:
                raise GitError("Could not parse restore commit history") from err
            commits.append(
                CommitInfo(
                    hash=parts[0].lstrip("\n"),
                    hash_short=parts[1],
                    message=parts[2],
                    author=parts[3],
                    timestamp=timestamp,
                )
            )
        return commits

    async def _get_restore_file_changes(
        self, target_hash: str, source_head: str
    ) -> list[RestoreFileChange]:
        """Return path changes between a target snapshot and current HEAD."""
        output = await self._run_git(
            "diff", "--name-status", "-z", target_hash, source_head
        )
        tokens = output.split("\x00") if output else []
        changes: list[RestoreFileChange] = []
        index = 0
        while index < len(tokens) and tokens[index]:
            status = tokens[index]
            index += 1
            if status.startswith(("R", "C")):
                if index + 1 >= len(tokens):
                    raise GitError("Could not parse renamed restore paths")
                old_path, new_path = tokens[index], tokens[index + 1]
                index += 2
                path = new_path
            else:
                if index >= len(tokens):
                    raise GitError("Could not parse restore paths")
                old_path = None
                path = tokens[index]
                index += 1
            changes.append(
                RestoreFileChange(
                    status=status,
                    path=path,
                    old_path=old_path,
                )
            )
        return changes

    async def _get_restore_numstat(
        self, target_hash: str, source_head: str
    ) -> tuple[int, int, int]:
        """Return total additions, deletions, and binary file count."""
        output = await self._run_git(
            "diff", "--numstat", "-z", target_hash, source_head
        )
        additions = deletions = binary_files = 0
        for record in output.split("\x00") if output else []:
            if not record:
                continue
            parts = record.split("\t", 2)
            if len(parts) < 2:
                continue
            added, deleted = parts[:2]
            if added == "-" or deleted == "-":
                binary_files += 1
                continue
            try:
                additions += int(added)
                deletions += int(deleted)
            except ValueError:
                continue
        return additions, deletions, binary_files

    async def _assert_no_plain_secrets_in_tree(self, target_hash: str) -> None:
        """Refuse a restore target whose tree tracks a plaintext secret.

        Restoring it would commit that plaintext again. Symbolic links
        (mode 120000) are skipped, as in ``get_tracked_plain_secrets``.

        Raises:
            InvalidRestoreTargetError: If the tree tracks a plaintext secret.
        """
        if self._sops_manager is None:
            return
        output = await self._run_git("ls-tree", "-r", "-z", target_hash)
        paths: list[str] = []
        for entry in output.split("\x00"):
            # "<mode> <type> <object>\t<path>"
            info, separator, path = entry.partition("\t")
            if not separator or info.startswith("120000 "):
                continue
            if self._sops_manager.is_plain_secret_path(path):
                paths.append(path)
        if paths:
            raise InvalidRestoreTargetError(
                "The selected commit tracks plaintext secret file(s) and "
                "cannot be restored while SOPS encryption is enabled: "
                + ", ".join(paths)
            )

    async def get_restore_preview(self, commit_ref: str) -> RestorePreview:
        """Build a non-mutating preview of restoring a historical commit.

        Raises:
            InvalidRestoreTargetError: If the target is invalid, matches HEAD,
                or tracks a plaintext secret while SOPS is enabled.
        """
        target = await self.resolve_restore_target(commit_ref)
        await self._assert_no_plain_secrets_in_tree(target.hash)
        source_head = await self.get_head_sha()
        commits = await self._get_restore_commits(target.hash, source_head)
        changed_files = await self._get_restore_file_changes(
            source_head, target.hash
        )
        if not changed_files:
            raise InvalidRestoreTargetError(
                "The selected commit has the same tracked file tree as HEAD"
            )
        additions, deletions, binary_files = await self._get_restore_numstat(
            source_head, target.hash
        )
        return RestorePreview(
            source_head=source_head,
            target=target,
            commits=commits,
            changed_files=changed_files,
            additions=additions,
            deletions=deletions,
            binary_files=binary_files,
        )

    async def restore_snapshot(
        self,
        target_ref: str,
        expected_head: str,
        validate: Callable[[], Awaitable[list[str]]] | None = None,
    ) -> RestoreResult:
        """Restore a historical tree as a new commit without rewriting history.

        With SOPS enabled, pending secret edits are encrypted first, so they
        show up as local changes and refuse the restore. The sidecars the
        restore changes are decrypted; if anything fails, HEAD and the
        plaintext secrets are both rolled back. A secret saved during the
        restore is kept; if the restore changes it too, it fails with
        SecretsError.

        Raises:
            InvalidRestoreTargetError: If the target is invalid or tracks a
                plaintext secret while SOPS is enabled.
            DirtyWorkingTreeError: If there are local changes.
            StaleRestorePreviewError: If HEAD changed since the preview.
            RestoreValidationError: If validation fails (after rolling back).
            TrackedPlaintextSecretError: If a plaintext secret is tracked.
            SecretsError: If SOPS fails (after rolling back).
        """
        await self.assert_repository_layout_safe()
        current_head = await self.get_head_sha()
        if current_head != expected_head:
            raise StaleRestorePreviewError(
                "Repository history changed after the restore preview was created"
            )
        # Snapshot before encrypting: a secret saved afterwards then differs
        # from it and counts as saved during the restore.
        plain_secrets_backup = await self._backup_plain_secrets()
        await self._protect_sops_plaintext_secrets()
        if not await self.is_worktree_clean():
            raise DirtyWorkingTreeError(
                "Commit, sync, or discard all local changes before restoring"
            )

        preview = await self.get_restore_preview(target_ref)
        if preview.source_head != expected_head:
            raise StaleRestorePreviewError(
                "Repository history changed after the restore preview was created"
            )

        original_head = current_head
        restore_verified = False
        restore_commit: CommitInfo | None = None
        rollback = (
            _MergedSecrets(plain_secrets_backup)
            if plain_secrets_backup is not None
            else None
        )
        sync_state = self._sync_state()
        try:
            await self._run_git(
                "read-tree", "--reset", "-u", preview.target.hash
            )
            staged_paths = await self._run_git(
                "diff", "--cached", "--name-only"
            )
            if not staged_paths:
                raise InvalidRestoreTargetError(
                    "The selected commit has the same tracked file tree as HEAD"
                )

            if plain_secrets_backup is not None:
                rollback = await self._track_merged_secrets(
                    plain_secrets_backup, original_head
                )
                await self._apply_merged_secrets(rollback)

            if validate is not None:
                errors = await validate()
                if errors:
                    raise RestoreValidationError(errors)

            subject = (
                f"revert: restore configuration to {preview.target.hash_short}"
            )
            body = (
                f"Restores tracked configuration snapshot from commit "
                f"{preview.target.hash}.\n\nOriginal subject: "
                f"{preview.target.message}"
            )
            await self._run_git("commit", "-m", subject, "-m", body)

            restore_commit = await self._get_commit_info("HEAD")
            restore_tree = await self._run_git("rev-parse", "HEAD^{tree}")
            target_tree = await self._run_git(
                "rev-parse", f"{preview.target.hash}^{{tree}}"
            )
            if restore_tree != target_tree:
                raise RestoreError(
                    "Restore commit tree does not match the selected target tree"
                )
            restore_verified = True
        except BaseException:
            if not restore_verified:
                try:
                    await asyncio.shield(self.reset_hard(original_head))
                except GitError as rollback_err:
                    _LOGGER.critical(
                        "Could not roll back failed restore to %s: %s",
                        original_head[:8],
                        rollback_err,
                    )
                if rollback is not None:
                    await asyncio.shield(
                        self._restore_plain_secrets_after_failure(
                            rollback, sync_state
                        )
                    )
            raise

        if restore_commit is None:
            raise RestoreError("Restore commit metadata is unavailable")

        return RestoreResult(
            commit=restore_commit,
            target=preview.target,
            commits_restored=len(preview.commits),
            changed_files=[change.path for change in preview.changed_files],
        )

    async def get_log(self, count: int = 10) -> list[CommitInfo]:
        """Get recent commit history."""
        if count <= 0:
            return []
        commits: list[CommitInfo] = []
        try:
            log_output = await self._run_git(
                "log",
                "-n",
                str(count),
                "--format=%H%x00%h%x00%s%x00%an%x00%aI%x00",
            )
            if not log_output:
                return commits

            fields = log_output.rstrip("\x00\n").split("\x00")
            for index in range(0, len(fields), 5):
                parts = fields[index : index + 5]
                if len(parts) != 5:
                    raise GitError("Could not parse commit history")
                try:
                    timestamp = datetime.fromisoformat(parts[4].strip())
                except ValueError:
                    timestamp = datetime.now(tz=timezone.utc)
                commits.append(
                    CommitInfo(
                        hash=parts[0].lstrip("\n"),
                        hash_short=parts[1],
                        message=parts[2],
                        author=parts[3],
                        timestamp=timestamp,
                    )
                )
        except GitError:
            pass

        return commits

    async def get_diff(self) -> str:
        """Get the current diff of uncommitted changes."""
        return await self._get_uncommitted_diff()

    async def get_ai_diff(self) -> str:
        """Get a context-free word diff optimized for AI summarization."""
        return await self._get_uncommitted_diff(
            "--no-ext-diff",
            "--no-color",
            "--unified=0",
            "--word-diff=porcelain",
            "--word-diff-regex=[[:alnum:]_./:@+-]+|[^[:space:]]",
        )

    async def _get_uncommitted_diff(self, *options: str) -> str:
        """Return the unstaged and staged changes, or "" if Git fails.

        With SOPS enabled, plaintext secrets are left out and age keys are
        redacted: the result is shown to users and sent to AI agents.
        """
        try:
            parts = []
            for source in ((), ("--cached",)):
                exclude = await self._plain_secret_exclusions(*source)
                parts.append(
                    await self._run_git("diff", *source, *options, *exclude)
                )
        except GitError:
            return ""
        combined = "\n".join(part for part in parts if part)
        if self._sops_manager is None:
            return combined
        return _AGE_SECRET_KEY.sub("AGE-SECRET-KEY-[REDACTED]", combined)

    async def _plain_secret_exclusions(self, *source: str) -> list[str]:
        """Return diff arguments that leave out changed plaintext secrets."""
        if self._sops_manager is None:
            return []
        changed = await self._run_git(
            "diff", *source, "--name-only", "--no-renames", "-z"
        )
        secrets = [
            f":(exclude,top,literal){path}"
            for path in changed.split("\x00")
            if path and self.is_plain_secret_path(path)
        ]
        return ["--", *secrets] if secrets else []

    async def setup_gitignore(
        self,
        skip_defaults: bool = False,
        additional_entries: Sequence[str] = (),
    ) -> bool:
        """Create or update .gitignore with security defaults."""
        try:
            return await asyncio.to_thread(
                self._setup_gitignore_sync,
                skip_defaults,
                additional_entries,
            )
        except OSError as err:
            raise GitError(f"Could not update .gitignore: {err}") from err

    def _setup_gitignore_sync(
        self,
        skip_defaults: bool = False,
        additional_entries: Sequence[str] = (),
    ) -> bool:
        """Synchronous implementation of setup_gitignore."""
        if skip_defaults:
            # User manages .gitignore via UI; don't append defaults
            return False

        gitignore_path = Path(self._repo_path) / ".gitignore"
        existing_entries: set[str] = set()
        modified = False

        if gitignore_path.exists():
            content = gitignore_path.read_text(encoding="utf-8")
            existing_entries = {
                line.strip()
                for line in content.splitlines()
                if line.strip() and not line.strip().startswith("#")
            }
        else:
            content = ""

        entries_to_add: list[str] = []
        for entry in (*DEFAULT_GITIGNORE_ENTRIES, *additional_entries):
            clean = entry.strip()
            if not clean or clean.startswith("#"):
                if not existing_entries:
                    entries_to_add.append(entry)
                continue
            if clean not in existing_entries:
                entries_to_add.append(entry)
                modified = True

        if modified or not gitignore_path.exists():
            if content and not content.endswith("\n"):
                content += "\n"
            if content and entries_to_add:
                content += "\n# Added by git-ha-ppens\n"

            content += "\n".join(entries_to_add) + "\n"
            gitignore_path.write_text(content, encoding="utf-8")
            _LOGGER.info("Updated .gitignore at %s", gitignore_path)
            return True

        return False

    async def get_unignored_gitignore_patterns(
        self,
        pattern_probes: Mapping[str, str],
    ) -> list[str]:
        """Return patterns whose representative path is not ignored by Git."""
        missing: list[str] = []
        for pattern, probe_path in pattern_probes.items():
            if not await self._is_path_ignored(probe_path):
                missing.append(pattern)
        return missing

    @staticmethod
    def _append_gitignore_patterns_sync(
        gitignore_path: Path,
        patterns: Sequence[str],
        comment: str,
    ) -> None:
        """Append a bounded group of missing patterns to .gitignore."""
        try:
            content = gitignore_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            content = ""

        if content and not content.endswith("\n"):
            content += "\n"
        if content:
            content += "\n"
        content += f"{comment}\n"
        content += "\n".join(patterns) + "\n"
        gitignore_path.write_text(content, encoding="utf-8")

    async def ensure_gitignore_patterns(
        self,
        pattern_probes: Mapping[str, str],
        *,
        comment: str,
    ) -> list[str]:
        """Append only patterns not already covered by existing ignore rules."""
        missing = await self.get_unignored_gitignore_patterns(pattern_probes)
        if not missing:
            return []

        gitignore_path = Path(self._repo_path) / ".gitignore"
        try:
            await asyncio.to_thread(
                self._append_gitignore_patterns_sync,
                gitignore_path,
                missing,
                comment,
            )
        except OSError as err:
            raise GitError(f"Could not update .gitignore: {err}") from err

        _LOGGER.info(
            "Added %d missing pattern(s) to %s",
            len(missing),
            gitignore_path,
        )
        return missing

    async def untrack_matching_files(
        self,
        patterns: Sequence[str],
    ) -> list[str]:
        """Remove root-relative glob matches from the index, never from disk."""
        await self.assert_repository_layout_safe()
        tracked_files: set[str] = set()
        for pattern in patterns:
            output = await self._run_git(
                "ls-files",
                "-z",
                "--",
                f":(top,glob){pattern}",
            )
            tracked_files.update(path for path in output.split("\x00") if path)

        # A tracked plaintext secret stays tracked: removing it here would
        # delete it from other clones without the repair's warning.
        sorted_files = sorted(
            path for path in tracked_files if not self.is_plain_secret_path(path)
        )
        for offset in range(0, len(sorted_files), 100):
            batch = sorted_files[offset : offset + 100]
            await self._run_git(
                "rm",
                "--cached",
                "-f",
                "--",
                *batch,
            )

        if sorted_files:
            _LOGGER.warning(
                "Removed %d ignored backup archive(s) from the Git index; "
                "files on disk were preserved",
                len(sorted_files),
            )
        return sorted_files

    async def apply_gitignore(self) -> None:
        """Remove tracked files that are now covered by .gitignore.

        Runs 'git rm -r --cached .' followed by 'git add -A'
        to re-apply .gitignore rules to the index.

        With SOPS enabled, a tracked plaintext secret refuses the call, since
        a new ignore rule would untrack it silently. Other secrets are
        encrypted and ignored before anything is staged.

        Raises:
            TrackedPlaintextSecretError: If a plaintext secret is tracked.
            SecretsError: If SOPS fails or a plaintext secret would be staged.
        """
        await self.assert_repository_layout_safe()
        await self._protect_sops_plaintext_secrets()
        await self._run_git("rm", "-r", "--cached", ".", check=False)
        await self._run_git("add", "-A")
        if self._sops_manager is not None:
            await self._assert_no_secrets_staged()
        _LOGGER.info("Re-applied .gitignore rules to tracked files")

    async def scan_for_secrets(self) -> list[dict[str, str]]:
        """Scan staged files for potential secrets."""
        findings: list[dict[str, str]] = []

        try:
            staged = await self._run_git("diff", "--cached", "--name-only", check=False)
            if not staged:
                staged = await self._run_git(
                    "ls-files", "--modified", check=False
                )
            if not staged:
                return findings

            compiled_patterns = [re.compile(p) for p in SECRET_PATTERNS]

            filepaths = [
                fp.strip()
                for fp in staged.splitlines()
                if fp.strip()
                and fp.strip().endswith(
                    (".yaml", ".yml", ".json", ".conf", ".cfg", ".ini", ".txt", ".env")
                )
            ]
            if self._sops_manager is not None:
                # SOPS sidecars and .sops.yaml hold only ciphertext and keys'
                # public halves; their metadata would be false positives.
                filepaths = [
                    fp
                    for fp in filepaths
                    if not fp.endswith(
                        (".enc.yaml", ".enc.yml", ".enc.json", ".sops.yaml", ".sops.yml")
                    )
                ]

            if filepaths:
                findings = await asyncio.to_thread(
                    self._scan_files_for_secrets_sync, filepaths, compiled_patterns
                )

        except GitError:
            pass

        if findings:
            _LOGGER.warning(
                "Secret scan found %d potential secret(s) in tracked files",
                len(findings),
            )

        return findings

    def _scan_files_for_secrets_sync(
        self,
        filepaths: list[str],
        compiled_patterns: list[re.Pattern[str]],
    ) -> list[dict[str, str]]:
        """Synchronous implementation of file scanning for secrets."""
        findings: list[dict[str, str]] = []

        for filepath in filepaths:
            full_path = Path(self._repo_path) / filepath
            if not full_path.is_file():
                continue

            try:
                content = full_path.read_text(encoding="utf-8", errors="ignore")
                for line_num, line in enumerate(content.splitlines(), 1):
                    for pattern in compiled_patterns:
                        if pattern.search(line):
                            findings.append(
                                {
                                    "file": filepath,
                                    "line": str(line_num),
                                    "pattern": pattern.pattern[:50],
                                }
                            )
                            break
            except OSError:
                continue

        return findings

    async def set_remote(self, url: str) -> None:
        """Configure the remote origin URL."""
        remotes = await self._run_git("remote", check=False)
        if "origin" in remotes.splitlines():
            await self._run_git("remote", "set-url", "origin", url)
        else:
            await self._run_git("remote", "add", "origin", url)
        _LOGGER.info("Remote origin set to %s", self._redact_url(url))

    @staticmethod
    def build_token_auth_url(
        url: str,
        token: str,
        username: str = DEFAULT_TOKEN_AUTH_USERNAME,
    ) -> str:
        """Return an HTTPS remote URL with the token embedded as userinfo.

        Plain HTTP is accepted only for local network hosts, mirroring the
        config-flow validation, so a token is never embedded into an
        unencrypted URL that points to the internet.
        """
        username = username.strip()
        token = token.strip()
        if not username:
            raise GitError("Authentication username cannot be empty")
        if not token:
            raise GitError("Authentication token cannot be empty")

        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        scheme_allowed = scheme == "https" or (
            scheme == "http" and is_local_http_remote_url(url)
        )
        if not scheme_allowed or not parsed.netloc:
            raise GitError(
                "Token authentication requires a valid HTTPS remote URL "
                "(HTTP is only allowed for local network hosts)"
            )

        # Token settings are authoritative, so replace any existing URL userinfo.
        remote_host = parsed.netloc.rsplit("@", 1)[-1]
        if not remote_host:
            raise GitError("Token authentication requires a remote host")

        userinfo = (
            f"{quote(username, safe='')}:{quote(token, safe='')}"
        )
        return urlunsplit(
            (
                parsed.scheme,
                f"{userinfo}@{remote_host}",
                parsed.path,
                parsed.query,
                parsed.fragment,
            )
        )

    async def configure_token_auth(
        self,
        url: str,
        token: str,
        username: str = DEFAULT_TOKEN_AUTH_USERNAME,
    ) -> None:
        """Configure token-based authentication by embedding in the remote URL."""
        await self.set_remote(self.build_token_auth_url(url, token, username))

    async def verify_token_auth(
        self,
        url: str,
        token: str,
        username: str = DEFAULT_TOKEN_AUTH_USERNAME,
    ) -> None:
        """Check that a token grants push access without storing it.

        A dry-run push is used because many hosts allow anonymous reads of
        public repositories and only challenge for credentials on writes.

        The dry run targets a unique branch name that does not exist on the
        remote. Creating a new ref is never rejected as non-fast-forward, so
        diverged histories, detached HEADs, and disabled Git push hints cannot
        turn valid credentials into a false failure. ``--dry-run`` stops after
        the authenticated ref negotiation, so nothing is created remotely.

        Raises:
            RemoteAuthenticationError: If the remote rejects the credentials.
            GitError: If the remote cannot be reached for another reason.
        """
        authed_url = self.build_token_auth_url(url, token, username)
        probe_ref = f"refs/heads/git-ha-ppens-auth-check-{uuid.uuid4().hex}"
        await self._run_git(
            "push",
            "--dry-run",
            "--porcelain",
            authed_url,
            f"HEAD:{probe_ref}",
        )

    async def configure_ssh_auth(
        self, ssh_key_path: str, known_hosts_path: str = ""
    ) -> None:
        """Configure SSH-based authentication."""
        key_path = Path(ssh_key_path)
        if not key_path.is_file():
            raise GitError(f"SSH key not found: {ssh_key_path}")

        # ~/.ssh belongs to the Home Assistant container and is lost when it
        # is recreated, so host keys are kept in the configured file, by
        # default next to the private key. ssh records new hosts in the first
        # file and checks both.
        known_hosts = known_hosts_path or str(
            key_path.absolute().with_name("known_hosts")
        )
        # ssh expands "%" tokens in this option.
        known_hosts = known_hosts.replace("%", "%%")
        options = f'UserKnownHostsFile="{known_hosts}" ~/.ssh/known_hosts'
        ssh_command = shlex.join(
            [
                "ssh",
                "-i",
                ssh_key_path,
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                options,
            ]
        )
        await self._run_git(
            "config", "core.sshCommand", ssh_command
        )
        _LOGGER.info("SSH authentication configured with key: %s", ssh_key_path)

    async def validate_ssh_signing_key(self, key_path: str) -> str | None:
        """Check that commits can be signed with the given SSH key.

        Only called when the user enables commit signing, so installations
        without signing never run these checks.

        Returns:
            None if signing works, otherwise a config flow error key.
        """
        if not key_path or not os.path.isabs(key_path):
            return "signing_key_not_found"
        if not await asyncio.to_thread(_is_readable_file, key_path):
            return "signing_key_not_found"

        version = parse_git_version(await self.get_git_version())
        if version is None or version < SSH_SIGNING_MIN_GIT_VERSION:
            return "signing_not_supported"
        if await asyncio.to_thread(shutil.which, "ssh-keygen") is None:
            return "signing_not_supported"

        if await self._is_signing_key_exposed(key_path):
            return "signing_key_not_ignored"
        if not await self._can_sign_with(key_path):
            return "signing_test_failed"
        return None

    async def _is_signing_key_exposed(self, key_path: str) -> bool:
        """Return whether a key inside the repository could be committed."""
        repo = os.path.realpath(self._repo_path)
        key = os.path.realpath(key_path)
        if os.path.commonpath([repo, key]) != repo:
            return False
        relative = os.path.relpath(key, repo)
        tracked = await self._run_git(
            "ls-files", "--", relative, check=False
        )
        if tracked:
            return True
        ignored = await self._run_git(
            "check-ignore", "--", relative, check=False
        )
        return not ignored

    async def _can_sign_with(self, key_path: str) -> bool:
        """Sign a test buffer exactly like Git does for SSH signatures."""
        try:
            process = await asyncio.create_subprocess_exec(
                "ssh-keygen", "-Y", "sign", "-n", "git", "-f", key_path,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # No controlling terminal and no askpass: a key protected by a
                # passphrase must fail here instead of waiting for input.
                start_new_session=True,
                env={**os.environ, "SSH_ASKPASS_REQUIRE": "never"},
            )
        except OSError as err:
            _LOGGER.warning("Could not run ssh-keygen: %s", err)
            return False
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(b"git-ha-ppens signing test\n"),
                timeout=_SIGNING_TEST_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            _LOGGER.warning("Test signature timed out")
            return False
        if process.returncode != 0 or b"BEGIN SSH SIGNATURE" not in stdout:
            _LOGGER.warning(
                "Test signature failed: %s",
                stderr.decode("utf-8", errors="replace").strip(),
            )
            return False
        return True

    @staticmethod
    def _redact_url(url: str) -> str:
        """Redact sensitive parts of a URL for logging."""
        try:
            parsed = urlsplit(url)
        except ValueError:
            return re.sub(r"://.*@", "://***@", url)

        if "@" not in parsed.netloc:
            return url

        remote_host = parsed.netloc.rsplit("@", 1)[-1]
        return urlunsplit(
            (
                parsed.scheme,
                f"***@{remote_host}",
                parsed.path,
                parsed.query,
                parsed.fragment,
            )
        )

    @classmethod
    def _redact_text(cls, text: str) -> str:
        """Redact credential-bearing HTTPS URLs embedded in arbitrary text."""
        return re.sub(
            r"https?://\S+",
            lambda match: cls._redact_url(match.group(0)),
            text,
        )
