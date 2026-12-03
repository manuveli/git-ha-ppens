"""Home Assistant repair flows for git-ha-ppens."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    AUTH_TOKEN,
    CONF_AUTH_METHOD,
    CONF_AUTH_TOKEN,
    CONF_AUTH_USERNAME,
    CONF_GIT_EMAIL,
    CONF_GIT_USER,
    CONF_REMOTE_URL,
    CONF_REPO_PATH,
    DEFAULT_TOKEN_AUTH_USERNAME,
    DOMAIN,
    REPAIR_REMOTE_AUTHENTICATION,
    REPAIR_TRACKED_PLAINTEXT_SECRET,
    REPAIR_UNSAFE_REPOSITORY_LAYOUT,
)
from .git_manager import GitError, GitManager, RemoteAuthenticationError
from .remote_auth import delete_remote_authentication_issue
from .repository_layout import delete_unsafe_repository_layout_issue
from .repository_migration import (
    RepositoryMigrationAssessment,
    RepositoryMigrationError,
    async_assess_esphome_repository_migration,
    async_migrate_esphome_repository,
)
from .tracked_secrets import (
    async_create_sops_manager,
    delete_tracked_secrets_issue,
    format_tracked_paths,
)

_CONFIRM_ESPHOME_STOPPED = "confirm_esphome_stopped"
_CONFIRM_UNTRACK_SECRETS = "confirm_untrack_secrets"
_UNTRACK_SECRETS_COMMIT_MESSAGE = "Auto: stop tracking plaintext secret files"
_MIGRATION_LOCKS = f"{DOMAIN}_repository_migration_locks"

_LOGGER = logging.getLogger(__name__)


class UnsafeRepositoryLayoutRepair(RepairsFlow):
    """Guide or migrate an unsafe embedded repository."""

    def __init__(
        self,
        issue_id: str,
        data: dict[str, str | int | float | None] | None,
    ) -> None:
        """Initialize the repair flow."""
        super().__init__()
        self.issue_id = issue_id
        self.data = data
        self._last_assessment: RepositoryMigrationAssessment | None = None

    @property
    def entry_id(self) -> str:
        """Return the affected config entry ID."""
        if isinstance(self.data, dict) and isinstance(
            self.data.get("entry_id"), str
        ):
            return cast(str, self.data["entry_id"])
        prefix = f"{REPAIR_UNSAFE_REPOSITORY_LAYOUT}_"
        return self.issue_id.removeprefix(prefix)

    async def _async_manager(self) -> GitManager | None:
        """Build a manager from the current config entry."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return None
        # The migration stages files, so it must see the SOPS secret list.
        return GitManager(
            entry.data[CONF_REPO_PATH],
            entry.data.get(CONF_GIT_USER, ""),
            entry.data.get(CONF_GIT_EMAIL, ""),
            sops_manager=await async_create_sops_manager(self.hass, entry.data),
        )

    def _migration_lock(self) -> asyncio.Lock:
        """Return the entry-specific migration lock."""
        locks: dict[str, asyncio.Lock] = self.hass.data.setdefault(
            _MIGRATION_LOCKS, {}
        )
        return locks.setdefault(self.entry_id, asyncio.Lock())

    async def _assess(
        self, manager: GitManager
    ) -> RepositoryMigrationAssessment:
        """Refresh and remember the automatic-migration assessment."""
        self._last_assessment = (
            await async_assess_esphome_repository_migration(manager)
        )
        return self._last_assessment

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Offer only repair paths that are safe for the current layout."""
        manager = await self._async_manager()
        if manager is None:
            return self.async_abort(reason="entry_removed")
        assessment = await self._assess(manager)
        try:
            paths = await manager.get_unsafe_repository_paths()
        except GitError:
            paths = []
        menu_options = ["manual"]
        if assessment.eligible:
            menu_options.insert(0, "migrate_esphome")
        return self.async_show_menu(
            step_id="init",
            menu_options=menu_options,
            description_placeholders={
                "paths": ", ".join(paths[:5]) or "unknown",
                "reason": assessment.reason,
            },
        )

    async def async_step_migrate_esphome(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm ownership is quiescent, then perform the migration."""
        errors: dict[str, str] = {}
        manager = await self._async_manager()
        if manager is None:
            return self.async_abort(reason="entry_removed")

        if user_input is not None:
            if not user_input.get(_CONFIRM_ESPHOME_STOPPED, False):
                errors["base"] = "confirm_required"
            else:
                try:
                    async with self._migration_lock():
                        runtime = (
                            self.hass.data.get(DOMAIN, {}).get(
                                self.entry_id, {}
                            )
                        )
                        coordinator = (
                            runtime.get("coordinator")
                            if isinstance(runtime, dict)
                            else None
                        )
                        if coordinator is None:
                            result = await async_migrate_esphome_repository(
                                manager
                            )
                        else:
                            async with coordinator.git_lock:
                                result = (
                                    await async_migrate_esphome_repository(
                                        manager
                                    )
                                )
                    delete_unsafe_repository_layout_issue(
                        self.hass, self.entry_id
                    )
                    self.hass.config_entries.async_schedule_reload(
                        self.entry_id
                    )
                    return self.async_create_entry(
                        title="",
                        data={},
                        description="migration_successful",
                        description_placeholders={
                            "backup_path": result.backup_path
                        },
                    )
                except RepositoryMigrationError as err:
                    _LOGGER.exception(
                        "ESPHome repository migration stopped safely: %s",
                        err.reason,
                    )
                    self._last_assessment = RepositoryMigrationAssessment(
                        False, err.reason
                    )
                    errors["base"] = "migration_failed"

        assessment = self._last_assessment or await self._assess(manager)
        return self.async_show_form(
            step_id="migrate_esphome",
            data_schema=vol.Schema(
                {vol.Required(_CONFIRM_ESPHOME_STOPPED, default=False): bool}
            ),
            errors=errors,
            description_placeholders={"reason": assessment.reason},
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Recheck the layout after the user completes the manual repair."""
        errors: dict[str, str] = {}
        manager = await self._async_manager()
        if manager is None:
            return self.async_abort(reason="entry_removed")

        paths: list[str] = []
        if user_input is not None:
            try:
                paths = await manager.get_unsafe_repository_paths()
            except GitError as err:
                _LOGGER.warning(
                    "Could not recheck repository layout: %s", err
                )
                errors["base"] = "recheck_failed"
            else:
                if paths:
                    errors["base"] = "still_unsafe"
                else:
                    delete_unsafe_repository_layout_issue(
                        self.hass, self.entry_id
                    )
                    self.hass.config_entries.async_schedule_reload(
                        self.entry_id
                    )
                    return self.async_create_entry(
                        title="",
                        data={},
                        description="manual_fix_complete",
                    )

        if not paths:
            try:
                paths = await manager.get_unsafe_repository_paths()
            except GitError:
                paths = []
        displayed_paths = ", ".join(paths[:5]) or "unknown"
        return self.async_show_form(
            step_id="manual",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"paths": displayed_paths},
        )


class RemoteAuthenticationRepair(RepairsFlow):
    """Let the user replace a rejected personal access token."""

    def __init__(
        self,
        issue_id: str,
        data: dict[str, str | int | float | None] | None,
    ) -> None:
        """Initialize the repair flow."""
        super().__init__()
        self.issue_id = issue_id
        self.data = data

    @property
    def entry_id(self) -> str:
        """Return the affected config entry ID."""
        if isinstance(self.data, dict) and isinstance(
            self.data.get("entry_id"), str
        ):
            return cast(str, self.data["entry_id"])
        prefix = f"{REPAIR_REMOTE_AUTHENTICATION}_"
        return self.issue_id.removeprefix(prefix)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Ask for a new token, verify it against the remote, then store it."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        if entry.data.get(CONF_AUTH_METHOD) != AUTH_TOKEN:
            return self.async_abort(reason="not_token_auth")
        remote_url = entry.data.get(CONF_REMOTE_URL, "")
        if not remote_url:
            return self.async_abort(reason="no_remote")

        current_username = entry.data.get(
            CONF_AUTH_USERNAME, DEFAULT_TOKEN_AUTH_USERNAME
        )
        errors: dict[str, str] = {}

        if user_input is not None:
            token = user_input.get(CONF_AUTH_TOKEN, "").strip()
            username = (
                user_input.get(CONF_AUTH_USERNAME, "").strip()
                or DEFAULT_TOKEN_AUTH_USERNAME
            )
            manager = GitManager(
                entry.data[CONF_REPO_PATH],
                entry.data.get(CONF_GIT_USER, ""),
                entry.data.get(CONF_GIT_EMAIL, ""),
            )
            if not token:
                errors[CONF_AUTH_TOKEN] = "token_required"
            else:
                try:
                    await manager.verify_token_auth(
                        remote_url, token, username
                    )
                except RemoteAuthenticationError:
                    errors["base"] = "invalid_auth"
                except GitError as err:
                    _LOGGER.warning(
                        "Could not verify the new access token: %s", err
                    )
                    errors["base"] = "cannot_connect"

            if not errors:
                delete_remote_authentication_issue(self.hass, self.entry_id)
                # The entry's update listener reloads the integration, which
                # rewrites the remote URL with the new credentials.
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={
                        **entry.data,
                        CONF_AUTH_TOKEN: token,
                        CONF_AUTH_USERNAME: username,
                    },
                )
                return self.async_create_entry(title="", data={})

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AUTH_TOKEN): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Required(
                        CONF_AUTH_USERNAME, default=current_username
                    ): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "remote_url": GitManager._redact_url(remote_url),
            },
        )


class TrackedPlaintextSecretRepair(RepairsFlow):
    """Stop tracking plaintext secrets so they can be committed encrypted."""

    def __init__(
        self,
        issue_id: str,
        data: dict[str, str | int | float | None] | None,
    ) -> None:
        """Initialize the repair flow."""
        super().__init__()
        self.issue_id = issue_id
        self.data = data

    @property
    def entry_id(self) -> str:
        """Return the affected config entry ID."""
        if isinstance(self.data, dict) and isinstance(
            self.data.get("entry_id"), str
        ):
            return cast(str, self.data["entry_id"])
        prefix = f"{REPAIR_TRACKED_PLAINTEXT_SECRET}_"
        return self.issue_id.removeprefix(prefix)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> RepairsFlowResult:
        """Confirm, then untrack the secrets and commit under the Git lock."""
        runtime = self.hass.data.get(DOMAIN, {}).get(self.entry_id)
        coordinator = (
            runtime.get("coordinator") if isinstance(runtime, dict) else None
        )
        if coordinator is None:
            return self.async_abort(reason="integration_not_loaded")
        manager: GitManager = coordinator.git_manager
        if not manager.sops_enabled:
            return self.async_abort(reason="sops_disabled")

        errors: dict[str, str] = {}
        # Home Assistant opens a repair flow with {"issue_id": ...}
        if user_input is not None and _CONFIRM_UNTRACK_SECRETS in user_input:
            if not user_input.get(_CONFIRM_UNTRACK_SECRETS, False):
                errors["base"] = "confirm_required"
            else:
                try:
                    async with coordinator.git_lock:
                        await manager.untrack_plain_secrets()
                        await manager.commit(_UNTRACK_SECRETS_COMMIT_MESSAGE)
                except GitError as err:
                    _LOGGER.warning(
                        "Could not stop tracking plaintext secrets: %s", err
                    )
                    errors["base"] = "untrack_failed"
                else:
                    delete_tracked_secrets_issue(self.hass, self.entry_id)
                    await coordinator.async_request_refresh()
                    return self.async_create_entry(title="", data={})

        paths: list[str] = []
        try:
            paths = await manager.get_tracked_plain_secrets()
        except GitError as err:
            _LOGGER.warning("Could not list tracked plaintext secrets: %s", err)
        else:
            if not paths and not errors:
                delete_tracked_secrets_issue(self.hass, self.entry_id)
                return self.async_abort(reason="no_tracked_secrets")
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {vol.Required(_CONFIRM_UNTRACK_SECRETS, default=False): bool}
            ),
            errors=errors,
            description_placeholders={"paths": format_tracked_paths(paths)},
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Create the matching Home Assistant repair flow."""
    del hass
    prefix = f"{REPAIR_UNSAFE_REPOSITORY_LAYOUT}_"
    if issue_id.startswith(prefix):
        return UnsafeRepositoryLayoutRepair(issue_id, data)
    if issue_id.startswith(f"{REPAIR_REMOTE_AUTHENTICATION}_"):
        return RemoteAuthenticationRepair(issue_id, data)
    if issue_id.startswith(f"{REPAIR_TRACKED_PLAINTEXT_SECRET}_"):
        return TrackedPlaintextSecretRepair(issue_id, data)
    raise ValueError(f"Unknown repair issue: {issue_id}")
