"""DataUpdateCoordinator for git-ha-ppens."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .ai_commit import async_generate_ai_commit_message
from .checks import async_run_pre_deploy_check, notify_check_failed
from .const import (
    DEFAULT_AUTO_GC,
    DEFAULT_AUTO_GC_INTERVAL_DAYS,
    DEFAULT_FETCH_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    EVENT_CHECK_FAILED,
    EVENT_COMMIT,
    EVENT_ERROR,
    EVENT_FETCH,
    EVENT_GC,
    EVENT_PULL,
    EVENT_PUSH,
    EVENT_RESTORE,
    EVENT_SOPS_DECRYPTED,
    EVENT_SOPS_ENCRYPTED,
    EVENT_SOPS_ERROR,
    SOPS_STATUS_KEY_MISSING,
    SOPS_STATUS_READY,
    SOPS_STATUS_SOPS_NOT_FOUND,
    STORAGE_KEY_PREFIX,
    STORAGE_LAST_FETCH_TIME,
    STORAGE_LAST_GC_TIME,
    STORAGE_LAST_PULL_TIME,
    STORAGE_LAST_PUSH_TIME,
    STORAGE_VERSION,
)
from .git_garbage import update_large_git_garbage_issue
from .git_manager import (
    GarbageCollectionResult,
    GitError,
    GitManager,
    GitStatus,
    IncomingSecretsError,
    IndexLockError,
    PreDeployCheckError,
    RepositoryMetrics,
    RestoreResult,
    RestoreValidationError,
    SecretsError,
)
from .index_lock import (
    create_stale_index_lock_issue,
    delete_stale_index_lock_issue,
)
from .push_rejected import (
    create_push_rejected_issue_from_error,
    delete_push_rejected_issue,
)
from .remote_auth import (
    create_remote_authentication_issue_from_error,
    delete_remote_authentication_issue,
)
from .repository_layout import (
    async_ensure_repository_layout_safe,
    create_repository_layout_issue_from_error,
)
from .sops_manager import (
    SopsBinaryNotFoundError,
    SopsConfigError,
    SopsError,
    SopsManager,
)
from .tracked_secrets import (
    async_sync_tracked_secrets_issue,
    create_tracked_secrets_issue_from_error,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class RestoreOperationResult:
    """Describe a restore and its optional remote push."""

    restore: RestoreResult
    pushed: bool
    push_error: str | None = None


class GitHaPpensCoordinator(DataUpdateCoordinator[GitStatus]):
    """Coordinator to poll git repository status."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        git_manager: GitManager,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        auto_pull: bool = False,
        remote_configured: bool = False,
        fetch_interval: int = DEFAULT_FETCH_INTERVAL,
        pre_deploy_check: bool = False,
        ai_commit_enabled: bool = False,
        ai_agent_id: str = "",
        auto_push: bool = False,
        auto_gc: bool = DEFAULT_AUTO_GC,
        auto_gc_interval_days: int = DEFAULT_AUTO_GC_INTERVAL_DAYS,
        remote_polling: bool = True,
        pre_deploy_fail_open: bool = False,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self.git_manager = git_manager
        self._entry_id = entry_id
        self._store: Store[dict[str, str]] = Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PREFIX}.{entry_id}"
        )
        self._auto_pull = auto_pull
        self._auto_push = auto_push
        self._auto_gc = auto_gc
        self._auto_gc_interval = timedelta(days=auto_gc_interval_days)
        self._remote_configured = remote_configured
        self._fetch_interval = fetch_interval
        self._remote_polling = remote_polling
        self._pending_webhook_ref: str | None = None
        self._pre_deploy_check = pre_deploy_check
        self._pre_deploy_fail_open = pre_deploy_fail_open
        self._ai_commit_enabled = ai_commit_enabled
        self._ai_agent_id = ai_agent_id
        self.git_lock = asyncio.Lock()
        # Repository maintenance runs on its own timer, never inside the status
        # poll, because a garbage collection can take minutes on large repos.
        self._repository_metrics: RepositoryMetrics | None = None
        self._last_gc_time: datetime | None = None
        self._last_auto_gc_attempt: datetime | None = None
        self._maintenance_running = False
        # Entities cannot await SopsManager.is_ready, so each poll caches it.
        self._sops_status: str | None = None
        self._sops_check_failing = False

        self._last_fetch_time: datetime | None = None
        self._last_pull_time: datetime | None = None
        self._last_push_time: datetime | None = None
        self._last_auto_push_failure_time: datetime | None = None
        # Remote SHA whose merge was blocked by a failed pre-deploy check; skip
        # re-attempting (and re-running the heavy check) until it changes.
        self._blocked_remote_sha: str | None = None
        # After a SOPS failure before merging (only with SOPS enabled),
        # auto-pull waits one fetch interval instead of retrying every poll.
        self._last_auto_pull_secrets_failure: datetime | None = None

    @property
    def last_fetch_time(self) -> datetime | None:
        """Return the last fetch timestamp."""
        return self._last_fetch_time

    @property
    def last_pull_time(self) -> datetime | None:
        """Return the last pull timestamp."""
        return self._last_pull_time

    @property
    def last_push_time(self) -> datetime | None:
        """Return the last push timestamp."""
        return self._last_push_time

    @property
    def remote_configured(self) -> bool:
        """Return whether a remote repository is configured."""
        return self._remote_configured

    @property
    def entry_id(self) -> str:
        """Return the config entry ID owning this coordinator."""
        return self._entry_id

    @property
    def repository_metrics(self) -> RepositoryMetrics | None:
        """Return the latest repository size metrics, if measured yet."""
        return self._repository_metrics

    @property
    def last_gc_time(self) -> datetime | None:
        """Return the time of the last successful garbage collection."""
        return self._last_gc_time

    @property
    def auto_gc_enabled(self) -> bool:
        """Return whether scheduled garbage collection is enabled."""
        return self._auto_gc

    @property
    def sops_status(self) -> str | None:
        """Return the SOPS readiness found by the last poll, if checked."""
        return self._sops_status

    async def _async_refresh_sops_status(self, sops_manager: SopsManager) -> None:
        """Cache whether SOPS can run, without failing the status poll."""
        try:
            await sops_manager.get_binary_path()
            ready = await sops_manager.is_ready()
        except SopsBinaryNotFoundError:
            status = SOPS_STATUS_SOPS_NOT_FOUND
        except Exception as err:  # noqa: BLE001 - the poll must go on
            # A lasting failure is reported once, not on every poll.
            log = _LOGGER.debug if self._sops_check_failing else _LOGGER.warning
            log("Could not check whether SOPS is ready: %s", err)
            self._sops_check_failing = True
            self._sops_status = None
            return
        else:
            status = SOPS_STATUS_READY if ready else SOPS_STATUS_KEY_MISSING
        self._sops_status = status
        self._sops_check_failing = False

    def _apply_repository_metrics(self, metrics: RepositoryMetrics) -> None:
        """Store fresh metrics, update the repair, and notify entities."""
        self._repository_metrics = metrics
        update_large_git_garbage_issue(
            self.hass, self._entry_id, metrics.garbage_size
        )
        self.async_update_listeners()

    async def async_refresh_repository_metrics(self) -> RepositoryMetrics | None:
        """Measure the Git directory; failures never affect other operations."""
        try:
            metrics = await self.git_manager.get_repository_metrics()
        except (GitError, OSError) as err:
            _LOGGER.warning("Could not refresh repository size metrics: %s", err)
            return None
        self._apply_repository_metrics(metrics)
        return metrics

    def auto_gc_due(self, now: datetime) -> bool:
        """Return whether a scheduled garbage collection should run now.

        Failed attempts count as well, so a failing collection is retried only
        after the configured interval instead of on every maintenance tick.
        """
        if not self._auto_gc:
            return False
        references = [
            value
            for value in (self._last_gc_time, self._last_auto_gc_attempt)
            if value is not None
        ]
        if not references:
            return True
        return now - max(references) >= self._auto_gc_interval

    async def async_run_garbage_collection(
        self, *, auto: bool
    ) -> GarbageCollectionResult | None:
        """Run a safe garbage collection and publish its result.

        Automatic runs are skipped while another Git operation holds the lock
        and never raise. Manual runs wait for the lock and re-raise errors after
        publishing them, like the other manual operations.
        """
        operation = "auto_gc" if auto else "gc"
        if auto:
            if self.git_lock.locked():
                _LOGGER.debug("Skipping auto-GC: another git operation in progress")
                return None
            self._last_auto_gc_attempt = datetime.now(tz=timezone.utc)

        try:
            async with self.git_lock:
                result = await self.git_manager.garbage_collect()
        except GitError as err:
            _LOGGER.warning("Git garbage collection failed: %s", err)
            self.hass.bus.async_fire(
                EVENT_ERROR,
                {"operation": operation, "error": str(err)},
            )
            if auto:
                return None
            raise

        self._last_gc_time = datetime.now(tz=timezone.utc)
        await self._async_save_timestamps()
        self._apply_repository_metrics(result.after)
        self.hass.bus.async_fire(
            EVENT_GC,
            {
                "git_dir_size_before": result.before.git_dir_size,
                "git_dir_size_after": result.after.git_dir_size,
                "garbage_size_before": result.before.garbage_size,
                "garbage_size_after": result.after.garbage_size,
                "freed_bytes": result.freed_bytes,
                "auto": auto,
            },
        )
        return result

    async def async_run_maintenance(self) -> None:
        """Run periodic repository maintenance outside the status poll.

        Overlapping runs are skipped, so a long garbage collection never
        queues further runs behind it.
        """
        if self._maintenance_running:
            _LOGGER.debug("Skipping repository maintenance: previous run active")
            return
        self._maintenance_running = True
        try:
            if self.auto_gc_due(datetime.now(tz=timezone.utc)):
                result = await self.async_run_garbage_collection(auto=True)
                if result is not None:
                    # Metrics were already refreshed from the GC result.
                    return
            await self.async_refresh_repository_metrics()
        finally:
            self._maintenance_running = False

    async def async_load_stored_timestamps(self) -> None:
        """Load persisted operation timestamps for this config entry."""
        try:
            data = await self._store.async_load()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Could not load stored runtime state for git-ha-ppens entry %s: %s",
                self._entry_id,
                err,
            )
            return

        if not data:
            return

        if not isinstance(data, Mapping):
            _LOGGER.warning(
                "Ignoring invalid stored runtime state for git-ha-ppens entry %s",
                self._entry_id,
            )
            return

        self._last_fetch_time = self._parse_stored_timestamp(
            data, STORAGE_LAST_FETCH_TIME
        )
        self._last_pull_time = self._parse_stored_timestamp(
            data, STORAGE_LAST_PULL_TIME
        )
        self._last_push_time = self._parse_stored_timestamp(
            data, STORAGE_LAST_PUSH_TIME
        )
        self._last_gc_time = self._parse_stored_timestamp(
            data, STORAGE_LAST_GC_TIME
        )

    async def async_record_fetch_time(self) -> None:
        """Record that a fetch just happened."""
        self._last_fetch_time = datetime.now(tz=timezone.utc)
        await self._async_save_timestamps()

    async def async_record_push_time(self) -> None:
        """Record that a push just happened."""
        self._last_push_time = datetime.now(tz=timezone.utc)
        self._last_auto_push_failure_time = None
        delete_remote_authentication_issue(self.hass, self._entry_id)
        delete_push_rejected_issue(self.hass, self._entry_id)
        await self._async_save_timestamps()

    def record_auto_push_failure(self) -> None:
        """Start the coordinator backoff after an automatic push failure."""
        self._last_auto_push_failure_time = datetime.now(tz=timezone.utc)

    async def async_record_pull_time(self) -> None:
        """Record that a pull just happened."""
        self._last_pull_time = datetime.now(tz=timezone.utc)
        delete_remote_authentication_issue(
            self.hass, self._entry_id, write_succeeded=False
        )
        await self._async_save_timestamps()

    def _parse_stored_timestamp(
        self, data: Mapping[str, Any], key: str
    ) -> datetime | None:
        """Parse a stored ISO timestamp as UTC."""
        value = data.get(key)
        if value in (None, ""):
            return None
        if not isinstance(value, str):
            _LOGGER.warning("Ignoring invalid %s value in stored runtime state", key)
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            _LOGGER.warning(
                "Ignoring malformed %s value in stored runtime state: %s",
                key,
                value,
            )
            return None

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    async def _async_save_timestamps(self) -> None:
        """Persist operation timestamps for this config entry."""
        data = {
            STORAGE_LAST_FETCH_TIME: self._format_timestamp(self._last_fetch_time),
            STORAGE_LAST_PULL_TIME: self._format_timestamp(self._last_pull_time),
            STORAGE_LAST_PUSH_TIME: self._format_timestamp(self._last_push_time),
            STORAGE_LAST_GC_TIME: self._format_timestamp(self._last_gc_time),
        }
        try:
            await self._store.async_save(
                {key: value for key, value in data.items() if value is not None}
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "Could not save runtime state for git-ha-ppens entry %s: %s",
                self._entry_id,
                err,
            )

    @staticmethod
    def _format_timestamp(value: datetime | None) -> str | None:
        """Format a timestamp for storage."""
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat()

    def pre_deploy_validator(
        self,
    ) -> Callable[[], Awaitable[list[str]]] | None:
        """Return a validation callback for remote merges, or None if disabled."""
        if not self._pre_deploy_check:
            return None

        async def _validate() -> list[str]:
            return await async_run_pre_deploy_check(
                self.hass,
                self.git_manager.repo_path,
                fail_open=self._pre_deploy_fail_open,
            )

        return _validate

    async def async_adopt_encrypted_secrets(self) -> None:
        """Bring back plaintext secrets from their sidecars after setup.

        Only registered with SOPS enabled. Failures are logged and shown by
        the SOPS repair; they never fail the setup.
        """
        async with self.git_lock:
            try:
                await self.git_manager.adopt_encrypted_secrets()
            except GitError as err:
                _LOGGER.warning("Could not decrypt secrets after setup: %s", err)
        await self.async_request_refresh()

    async def async_handle_pre_deploy_failure(
        self,
        errors: list[str],
        *,
        auto: bool,
        remote_sha: str | None = None,
    ) -> None:
        """Publish and remember a rejected remote configuration revision."""
        if remote_sha is None:
            try:
                remote_sha = await self.git_manager.get_upstream_sha()
            except GitError:
                remote_sha = ""

        self._blocked_remote_sha = remote_sha or None
        if auto:
            self.record_auto_push_failure()
        self.hass.bus.async_fire(
            EVENT_CHECK_FAILED,
            {"errors": errors, "auto": auto},
        )
        notify_check_failed(self.hass, errors)

    def restore_validator(self) -> Callable[[], Awaitable[list[str]]]:
        """Return the mandatory validator for a manual snapshot restore."""

        async def _validate() -> list[str]:
            return await async_run_pre_deploy_check(
                self.hass,
                self.git_manager.repo_path,
            )

        return _validate

    async def async_manual_push(self) -> int:
        """Push local commits and publish the manual operation result."""
        try:
            async with self.git_lock:
                await async_ensure_repository_layout_safe(
                    self.hass, self._entry_id, self.git_manager
                )
                commits_pushed = await self.git_manager.push(
                    validate=self.pre_deploy_validator()
                )
                await self.async_record_push_time()
        except PreDeployCheckError as err:
            await self.async_handle_pre_deploy_failure(err.errors, auto=False)
            await self.async_request_refresh()
            raise
        except GitError as err:
            self.record_auto_push_failure()
            create_repository_layout_issue_from_error(
                self.hass, self._entry_id, err
            )
            create_remote_authentication_issue_from_error(
                self.hass, self._entry_id, "push", err
            )
            create_push_rejected_issue_from_error(
                self.hass, self._entry_id, "push", err
            )
            create_tracked_secrets_issue_from_error(
                self.hass, self._entry_id, err
            )
            self.hass.bus.async_fire(
                EVENT_ERROR, {"operation": "push", "error": str(err)}
            )
            raise

        self.hass.bus.async_fire(EVENT_PUSH, {"commits_pushed": commits_pushed})
        _LOGGER.info("Pushed %d commit(s) to remote", commits_pushed)
        await self.async_request_refresh()
        return commits_pushed

    async def async_manual_commit_and_push(self) -> int:
        """Commit all pending changes and immediately push them."""
        try:
            async with self.git_lock:
                await async_ensure_repository_layout_safe(
                    self.hass, self._entry_id, self.git_manager
                )
                message = None
                if self._ai_commit_enabled:
                    try:
                        diff = await self.git_manager.get_ai_diff()
                        porcelain = await self.git_manager._run_git(
                            "status", "--porcelain", check=False
                        )
                        if diff or porcelain:
                            message = await async_generate_ai_commit_message(
                                self.hass,
                                diff,
                                porcelain,
                                self._ai_agent_id,
                            )
                    except GitError:
                        pass

                commit_info = await self.git_manager.commit(message)
                if commit_info:
                    delete_stale_index_lock_issue(self.hass, self._entry_id)
                    self.hass.bus.async_fire(
                        EVENT_COMMIT,
                        {
                            "hash": commit_info.hash_short,
                            "message": commit_info.message,
                            "author": commit_info.author,
                            "changed_files": commit_info.changed_files,
                            "auto": False,
                        },
                    )
                    _LOGGER.info(
                        "Push button committed: %s - %s",
                        commit_info.hash_short,
                        commit_info.message,
                    )

                commits_pushed = await self.git_manager.push(
                    validate=self.pre_deploy_validator()
                )
                await self.async_record_push_time()
        except PreDeployCheckError as err:
            await self.async_handle_pre_deploy_failure(err.errors, auto=False)
            await self.async_request_refresh()
            raise
        except GitError as err:
            self.record_auto_push_failure()
            create_repository_layout_issue_from_error(
                self.hass, self._entry_id, err
            )
            create_remote_authentication_issue_from_error(
                self.hass, self._entry_id, "push", err
            )
            create_push_rejected_issue_from_error(
                self.hass, self._entry_id, "push", err
            )
            create_tracked_secrets_issue_from_error(
                self.hass, self._entry_id, err
            )
            if isinstance(err, IndexLockError) and err.requires_repair:
                create_stale_index_lock_issue(
                    self.hass,
                    self._entry_id,
                    err.lock_path,
                )
            self.hass.bus.async_fire(
                EVENT_ERROR, {"operation": "push", "error": str(err)}
            )
            raise

        self.hass.bus.async_fire(
            EVENT_PUSH, {"commits_pushed": commits_pushed, "auto": False}
        )
        _LOGGER.info("Push button pushed %d commit(s) to remote", commits_pushed)
        await self.async_request_refresh()
        return commits_pushed

    async def async_manual_pull(self) -> int:
        """Pull remote commits and publish the manual operation result."""
        try:
            async with self.git_lock:
                await async_ensure_repository_layout_safe(
                    self.hass, self._entry_id, self.git_manager
                )
                pull_result = await self.git_manager.pull(
                    backup=True, validate=self.pre_deploy_validator()
                )
                await self.async_record_pull_time()
        except PreDeployCheckError as err:
            await self.async_handle_pre_deploy_failure(err.errors, auto=False)
            await self.async_request_refresh()
            raise
        except GitError as err:
            create_repository_layout_issue_from_error(
                self.hass, self._entry_id, err
            )
            create_remote_authentication_issue_from_error(
                self.hass, self._entry_id, "pull", err
            )
            self.hass.bus.async_fire(
                EVENT_ERROR, {"operation": "pull", "error": str(err)}
            )
            raise

        self.hass.bus.async_fire(
            EVENT_PULL,
            {
                "commits_pulled": pull_result.commits_pulled,
                "changed_files": pull_result.changed_files,
                "auto": False,
            },
        )
        _LOGGER.info(
            "Pulled %d commit(s) from remote",
            pull_result.commits_pulled,
        )
        await self.async_request_refresh()
        return pull_result.commits_pulled

    async def async_manual_fetch(self) -> None:
        """Fetch remote commits and publish the manual operation result."""
        try:
            async with self.git_lock:
                await self.git_manager.fetch()
                await self.async_record_fetch_time()
        except GitError as err:
            create_remote_authentication_issue_from_error(
                self.hass, self._entry_id, "fetch", err
            )
            self.hass.bus.async_fire(
                EVENT_ERROR, {"operation": "fetch", "error": str(err)}
            )
            raise

        delete_remote_authentication_issue(
            self.hass, self._entry_id, write_succeeded=False
        )
        self.hass.bus.async_fire(EVENT_FETCH, {"auto": False})
        _LOGGER.info("Fetched from remote")
        await self.async_request_refresh()

    async def async_discard_changes(self) -> int:
        """Discard staged and unstaged changes to tracked files."""
        try:
            async with self.git_lock:
                await async_ensure_repository_layout_safe(
                    self.hass, self._entry_id, self.git_manager
                )
                discarded_files = await self.git_manager.discard_changes()
        except GitError as err:
            create_repository_layout_issue_from_error(
                self.hass, self._entry_id, err
            )
            self.hass.bus.async_fire(
                EVENT_ERROR,
                {"operation": "discard_changes", "error": str(err)},
            )
            raise

        _LOGGER.info(
            "Discarded local changes in %d tracked file(s)",
            discarded_files,
        )
        await self.async_request_refresh()
        return discarded_files

    async def async_encrypt_secrets(
        self, files: Sequence[str] | None = None
    ) -> list[str]:
        """Encrypt configured secrets to their sidecars; return the sidecars written.

        Nothing is staged or committed.
        """
        return await self._async_run_sops_operation(
            "encrypt",
            EVENT_SOPS_ENCRYPTED,
            files,
            lambda sops_manager: sops_manager.encrypt_secrets(files),
        )

    async def async_decrypt_secrets(
        self, files: Sequence[str] | None = None
    ) -> list[str]:
        """Decrypt configured secrets from their sidecars; return the files written."""
        return await self._async_run_sops_operation(
            "decrypt",
            EVENT_SOPS_DECRYPTED,
            files,
            lambda sops_manager: sops_manager.decrypt_secrets(files),
        )

    async def _async_run_sops_operation(
        self,
        operation: str,
        success_event: str,
        requested: Sequence[str] | None,
        run: Callable[[SopsManager], Awaitable[list[str]]],
    ) -> list[str]:
        """Run a SOPS operation under the Git lock and publish its result.

        The error event names the affected files, or else the requested ones
        that are configured secrets; the error message, which may quote any
        requested name, only reaches the caller.

        Raises:
            SopsError: If SOPS is not enabled or the operation fails,
                including file system errors it did not wrap itself.
        """
        sops_manager = self.git_manager.sops_manager
        try:
            if sops_manager is None:
                raise SopsConfigError("SOPS is not enabled.")
            async with self.git_lock:
                try:
                    files = await run(sops_manager)
                except (OSError, UnicodeDecodeError) as err:
                    raise SopsError(f"Could not {operation} secrets: {err}") from err
        except SopsError as err:
            affected = err.files or [
                rel
                for rel in requested or []
                if sops_manager is not None and sops_manager.is_plain_secret_path(rel)
            ]
            self.hass.bus.async_fire(
                EVENT_SOPS_ERROR, {"operation": operation, "files": affected}
            )
            await self.async_request_refresh()
            raise

        self.hass.bus.async_fire(success_event, {"files": files})
        await self.async_request_refresh()
        return files

    async def async_restore_snapshot(
        self,
        target_hash: str,
        expected_head: str,
        *,
        push: bool,
    ) -> RestoreOperationResult:
        """Restore a historical snapshot and optionally push the new commit."""
        push_error: str | None = None
        push_validation_failed = False
        pushed = False
        commits_pushed = 0
        try:
            async with self.git_lock:
                await async_ensure_repository_layout_safe(
                    self.hass, self._entry_id, self.git_manager
                )
                restore_result = await self.git_manager.restore_snapshot(
                    target_hash,
                    expected_head,
                    validate=self.restore_validator(),
                )
                if push:
                    try:
                        commits_pushed = await self.git_manager.push(
                            validate=self.pre_deploy_validator()
                        )
                        await self.async_record_push_time()
                        pushed = True
                    except PreDeployCheckError as err:
                        await self.async_handle_pre_deploy_failure(
                            err.errors,
                            auto=False,
                        )
                        push_error = str(err)
                        push_validation_failed = True
                    except GitError as err:
                        self.record_auto_push_failure()
                        create_repository_layout_issue_from_error(
                            self.hass, self._entry_id, err
                        )
                        create_remote_authentication_issue_from_error(
                            self.hass, self._entry_id, "restore_push", err
                        )
                        create_push_rejected_issue_from_error(
                            self.hass, self._entry_id, "restore_push", err
                        )
                        create_tracked_secrets_issue_from_error(
                            self.hass, self._entry_id, err
                        )
                        push_error = str(err)
        except RestoreValidationError as err:
            self.hass.bus.async_fire(
                EVENT_CHECK_FAILED, {"errors": err.errors, "auto": False}
            )
            self.hass.bus.async_fire(
                EVENT_ERROR, {"operation": "restore", "error": str(err)}
            )
            await self.async_request_refresh()
            raise
        except GitError as err:
            create_repository_layout_issue_from_error(
                self.hass, self._entry_id, err
            )
            self.hass.bus.async_fire(
                EVENT_ERROR, {"operation": "restore", "error": str(err)}
            )
            await self.async_request_refresh()
            raise

        commit_info = restore_result.commit
        self.hass.bus.async_fire(
            EVENT_COMMIT,
            {
                "hash": commit_info.hash_short,
                "message": commit_info.message,
                "author": commit_info.author,
                "changed_files": restore_result.changed_files,
                "auto": False,
            },
        )
        if pushed:
            self.hass.bus.async_fire(
                EVENT_PUSH,
                {"commits_pushed": commits_pushed, "auto": False},
            )
        elif push_error is not None and not push_validation_failed:
            self.hass.bus.async_fire(
                EVENT_ERROR,
                {"operation": "restore_push", "error": push_error},
            )

        self.hass.bus.async_fire(
            EVENT_RESTORE,
            {
                "target_hash": restore_result.target.hash,
                "target_message": restore_result.target.message,
                "restore_hash": commit_info.hash,
                "commits_restored": restore_result.commits_restored,
                "changed_files": restore_result.changed_files,
                "pushed": pushed,
                "auto": False,
            },
        )
        await self.async_request_refresh()
        return RestoreOperationResult(
            restore=restore_result,
            pushed=pushed,
            push_error=push_error,
        )

    @callback
    def async_queue_webhook_refresh(self, ref: str) -> bool:
        """Queue one refresh for a push to the checked-out branch."""
        if self.data is None or ref != f"refs/heads/{self.data.branch}":
            return False
        if self._pending_webhook_ref == ref:
            return False
        self._pending_webhook_ref = ref
        return True

    async def _async_update_data(self) -> GitStatus:
        """Fetch git status from the repository."""
        webhook_ref = self._pending_webhook_ref
        self._pending_webhook_ref = None
        webhook_fetched = False
        if self._remote_configured and self._remote_polling and webhook_ref is None:
            await self._maybe_fetch()

        try:
            status = await self.git_manager.get_status()
            if self._remote_configured and webhook_ref == f"refs/heads/{status.branch}":
                webhook_fetched = await self._maybe_fetch(force=True)
                if webhook_fetched:
                    status = await self.git_manager.get_status()
        except GitError as err:
            raise UpdateFailed(f"Error fetching git status: {err}") from err

        if self.git_manager.sops_enabled:
            await async_sync_tracked_secrets_issue(
                self.hass, self._entry_id, self.git_manager
            )
            await self._async_refresh_sops_status(self.git_manager.sops_manager)

        if webhook_ref is not None and not webhook_fetched:
            return status
        if not self._remote_polling and not webhook_fetched:
            return status

        auto_push_attempted = False

        # Auto-pull if enabled and remote has new commits
        if self._auto_pull and self._remote_configured and status.behind > 0:
            if not webhook_fetched and self.git_lock.locked():
                _LOGGER.debug("Skipping auto-pull: another git operation in progress")
                return status

            if self._last_auto_pull_secrets_failure is not None and (
                datetime.now(tz=timezone.utc) - self._last_auto_pull_secrets_failure
            ).total_seconds() < self._fetch_interval:
                _LOGGER.debug("Skipping auto-pull during SOPS failure backoff")
                return status

            async with self.git_lock:
                if webhook_fetched:
                    status = await self.git_manager.get_status()
                    if webhook_ref != f"refs/heads/{status.branch}" or status.behind <= 0:
                        return status

                # Skip remote commits already blocked by a failed pre-deploy check
                # until the remote advances, to avoid re-running the heavy check
                # (and re-notifying) on every poll.
                upstream_sha = await self.git_manager.get_upstream_sha()
                if (
                    self._blocked_remote_sha is not None
                    and upstream_sha == self._blocked_remote_sha
                ):
                    _LOGGER.debug(
                        "Skipping auto-pull: remote %s previously blocked by "
                        "pre-deploy check",
                        upstream_sha[:8],
                    )
                    return status

                try:
                    await async_ensure_repository_layout_safe(
                        self.hass, self._entry_id, self.git_manager
                    )
                    should_push_merged_history = self._auto_push and status.ahead > 0
                    pull_result = await self.git_manager.pull(
                        backup=True, validate=self.pre_deploy_validator()
                    )
                    await self.async_record_pull_time()
                    self._blocked_remote_sha = None
                    self._last_auto_pull_secrets_failure = None
                    self.hass.bus.async_fire(
                        EVENT_PULL,
                        {
                            "commits_pulled": pull_result.commits_pulled,
                            "changed_files": pull_result.changed_files,
                            "auto": True,
                        },
                    )
                    _LOGGER.info(
                        "Auto-pull: %d commit(s) pulled from remote",
                        pull_result.commits_pulled,
                    )

                    # A divergent pull creates a local merge commit. When the
                    # user also enabled auto-push, publish that already-
                    # validated history so recovery completes without a manual
                    # Push-button action. A normal behind-only pull stays
                    # read-only with respect to the remote.
                    if (
                        should_push_merged_history
                        and pull_result.commits_pulled > 0
                    ):
                        auto_push_attempted = True
                        try:
                            commits_pushed = await self.git_manager.push(
                                validate=self.pre_deploy_validator()
                            )
                            await self.async_record_push_time()
                        except PreDeployCheckError as err:
                            _LOGGER.warning(
                                "Auto-push after divergent pull blocked by "
                                "pre-deploy check: %s",
                                err,
                            )
                            await self.async_handle_pre_deploy_failure(
                                err.errors,
                                auto=True,
                            )
                        except GitError as err:
                            self.record_auto_push_failure()
                            create_repository_layout_issue_from_error(
                                self.hass, self._entry_id, err
                            )
                            create_remote_authentication_issue_from_error(
                                self.hass, self._entry_id, "auto_push", err
                            )
                            create_push_rejected_issue_from_error(
                                self.hass, self._entry_id, "auto_push", err
                            )
                            create_tracked_secrets_issue_from_error(
                                self.hass, self._entry_id, err
                            )
                            _LOGGER.warning(
                                "Auto-push after divergent pull failed: %s",
                                err,
                            )
                            self.hass.bus.async_fire(
                                EVENT_ERROR,
                                {"operation": "auto_push", "error": str(err)},
                            )
                        else:
                            self.hass.bus.async_fire(
                                EVENT_PUSH,
                                {
                                    "commits_pushed": commits_pushed,
                                    "auto": True,
                                },
                            )
                            _LOGGER.info(
                                "Auto-push after divergent pull: %d commit(s) "
                                "pushed to remote",
                                commits_pushed,
                            )

                    # Re-fetch status so sensors reflect the post-pull state
                    try:
                        status = await self.git_manager.get_status()
                    except GitError:
                        pass

                except PreDeployCheckError as err:
                    _LOGGER.warning("Auto-pull blocked by pre-deploy check: %s", err)
                    await self.async_handle_pre_deploy_failure(
                        err.errors,
                        auto=True,
                        remote_sha=upstream_sha,
                    )
                    # Re-fetch status so sensors reflect the rolled-back state
                    try:
                        status = await self.git_manager.get_status()
                    except GitError:
                        pass

                except GitError as err:
                    if isinstance(err, IncomingSecretsError):
                        # The merge was rolled back. The same remote state
                        # would fail again, e.g. while the configured key
                        # cannot decrypt sidecars rotated elsewhere: wait for
                        # a new remote commit or a reload with a new key,
                        # instead of merging and resetting the live config on
                        # every poll. The SOPS repair explains why.
                        self._blocked_remote_sha = upstream_sha or None
                    elif isinstance(err, SecretsError):
                        self._last_auto_pull_secrets_failure = datetime.now(
                            tz=timezone.utc
                        )
                    create_repository_layout_issue_from_error(
                        self.hass, self._entry_id, err
                    )
                    create_remote_authentication_issue_from_error(
                        self.hass, self._entry_id, "auto_pull", err
                    )
                    _LOGGER.warning("Auto-pull failed: %s", err)
                    self.hass.bus.async_fire(
                        EVENT_ERROR,
                        {"operation": "auto_pull", "error": str(err)},
                    )

        return await self._maybe_auto_push_committed_history(
            status,
            skip=auto_push_attempted or webhook_fetched,
        )

    async def _maybe_auto_push_committed_history(
        self,
        status: GitStatus,
        *,
        skip: bool,
    ) -> GitStatus:
        """Push a clean local ahead state, including external commits."""
        if (
            skip
            or not self._auto_push
            or not self._remote_configured
            or status.dirty
            or (status.ahead != -1 and status.ahead <= 0)
            or (self._auto_pull and status.behind > 0)
        ):
            return status

        now = datetime.now(tz=timezone.utc)
        if self._last_auto_push_failure_time is not None:
            elapsed = (now - self._last_auto_push_failure_time).total_seconds()
            if elapsed < self._fetch_interval:
                _LOGGER.debug("Skipping auto-push during failure backoff")
                return status

        if self.git_lock.locked():
            _LOGGER.debug("Skipping auto-push: another git operation in progress")
            return status

        async with self.git_lock:
            try:
                refreshed = await self.git_manager.get_status()
            except GitError:
                return status

            if (
                refreshed.dirty
                or (refreshed.ahead != -1 and refreshed.ahead <= 0)
                or (self._auto_pull and refreshed.behind > 0)
            ):
                return refreshed

            if self._blocked_remote_sha is not None and refreshed.behind > 0:
                try:
                    upstream_sha = await self.git_manager.get_upstream_sha()
                except GitError:
                    upstream_sha = ""
                if upstream_sha == self._blocked_remote_sha:
                    _LOGGER.debug(
                        "Skipping auto-push: remote %s previously blocked by "
                        "pre-deploy check",
                        upstream_sha[:8],
                    )
                    return refreshed

            try:
                await async_ensure_repository_layout_safe(
                    self.hass, self._entry_id, self.git_manager
                )
                commits_pushed = await self.git_manager.push(
                    validate=self.pre_deploy_validator()
                )
                await self.async_record_push_time()
            except PreDeployCheckError as err:
                _LOGGER.warning(
                    "Auto-push of committed history blocked by pre-deploy "
                    "check: %s",
                    err,
                )
                await self.async_handle_pre_deploy_failure(
                    err.errors,
                    auto=True,
                )
            except GitError as err:
                self.record_auto_push_failure()
                create_repository_layout_issue_from_error(
                    self.hass, self._entry_id, err
                )
                create_remote_authentication_issue_from_error(
                    self.hass, self._entry_id, "auto_push", err
                )
                create_push_rejected_issue_from_error(
                    self.hass, self._entry_id, "auto_push", err
                )
                create_tracked_secrets_issue_from_error(
                    self.hass, self._entry_id, err
                )
                _LOGGER.warning("Auto-push of committed history failed: %s", err)
                self.hass.bus.async_fire(
                    EVENT_ERROR,
                    {"operation": "auto_push", "error": str(err)},
                )
            else:
                self.hass.bus.async_fire(
                    EVENT_PUSH,
                    {"commits_pushed": commits_pushed, "auto": True},
                )
                _LOGGER.info(
                    "Auto-push: %d existing commit(s) pushed to remote",
                    commits_pushed,
                )

            try:
                return await self.git_manager.get_status()
            except GitError:
                return refreshed

    async def _maybe_fetch(self, *, force: bool = False) -> bool:
        """Fetch when due or explicitly requested. Return whether it succeeded."""
        now = datetime.now(tz=timezone.utc)

        if not force and self._last_fetch_time is not None:
            elapsed = (now - self._last_fetch_time).total_seconds()
            if elapsed < self._fetch_interval:
                return False

        if not force and self.git_lock.locked():
            _LOGGER.debug("Skipping fetch: another git operation in progress")
            return False

        async with self.git_lock:
            try:
                await self.git_manager.fetch()
                await self.async_record_fetch_time()
                delete_remote_authentication_issue(
                    self.hass, self._entry_id, write_succeeded=False
                )
                self.hass.bus.async_fire(
                    EVENT_FETCH,
                    {"auto": True},
                )
                _LOGGER.debug("Auto-fetch completed")
                return True
            except GitError as err:
                create_remote_authentication_issue_from_error(
                    self.hass, self._entry_id, "auto_fetch", err
                )
                _LOGGER.warning("Auto-fetch failed: %s", err)
                # Record time even on failure to avoid hammering a broken remote
                await self.async_record_fetch_time()
                self.hass.bus.async_fire(
                    EVENT_ERROR,
                    {"operation": "auto_fetch", "error": str(err)},
                )
                return False
