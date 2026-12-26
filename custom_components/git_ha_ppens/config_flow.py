"""Config flow for git-ha-ppens integration."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    ConstantSelector,
    ConversationAgentSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util
from yarl import URL

from .const import (
    AUTH_NONE,
    AUTH_SSH,
    AUTH_TOKEN,
    AUTO_GC_INTERVAL_MAX_DAYS,
    AUTO_GC_INTERVAL_MIN_DAYS,
    CONF_AI_AGENT_ID,
    CONF_AI_COMMIT_MESSAGES,
    CONF_AUTH_METHOD,
    CONF_AUTH_TOKEN,
    CONF_AUTH_USERNAME,
    CONF_AUTO_COMMIT,
    CONF_AUTO_GC,
    CONF_AUTO_GC_INTERVAL_DAYS,
    CONF_AUTO_PULL,
    CONF_AUTO_PUSH,
    CONF_COMMIT_INTERVAL,
    CONF_COMMIT_SIGNING,
    CONF_FETCH_INTERVAL,
    CONF_GIT_EMAIL,
    CONF_GIT_USER,
    CONF_GITIGNORE_CONTENT,
    CONF_GITIGNORE_CUSTOM,
    CONF_PRE_DEPLOY_CHECK,
    CONF_PRE_DEPLOY_FAIL_OPEN,
    CONF_REMOTE_POLLING,
    CONF_REMOTE_URL,
    CONF_REPO_PATH,
    CONF_RESTORE_CONFIRM,
    CONF_RESTORE_PUSH,
    CONF_RESTORE_TARGET,
    CONF_SCAN_INTERVAL,
    CONF_SIGNING_KEY_PATH,
    CONF_SOPS_AGE_KEY,
    CONF_SOPS_AGE_RECIPIENT,
    CONF_SOPS_BINARY_PATH,
    CONF_SOPS_ENABLED,
    CONF_SOPS_SECRETS_FILES,
    CONF_SSH_KEY_PATH,
    CONF_WEBHOOK_ID,
    CONF_WEBHOOK_SECRET,
    DEFAULT_AUTO_GC,
    DEFAULT_AUTO_GC_INTERVAL_DAYS,
    DEFAULT_COMMIT_INTERVAL,
    DEFAULT_COMMIT_SIGNING,
    DEFAULT_FETCH_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SOPS_SECRETS_FILES,
    DEFAULT_TOKEN_AUTH_USERNAME,
    DOMAIN,
    RESTORE_HISTORY_LIMIT,
    RESTORE_PREVIEW_COMMIT_LIMIT,
    RESTORE_PREVIEW_FILE_LIMIT,
    SOPS_DOWNLOAD_VERSION,
    is_local_http_remote_url,
)
from .coordinator import GitHaPpensCoordinator
from .git_manager import (
    CommitInfo,
    DirtyWorkingTreeError,
    GitError,
    GitManager,
    InvalidRestoreTargetError,
    RestorePreview,
    RestoreValidationError,
    StaleRestorePreviewError,
)
from .git_webhook import is_valid_webhook_secret, webhook_url
from .sops_download import (
    SopsChecksumMismatchError,
    SopsDownloadError,
    download_sops,
)
from .sops_manager import (
    SidecarCheck,
    SopsBinaryNotFoundError,
    SopsConfigError,
    SopsError,
    SopsManager,
    age_secret_to_recipient,
    find_sops_binary,
    generate_age_keypair,
    sops_download_asset,
    validate_age_recipient,
    verified_downloaded_sops,
    validate_age_secret_key,
)
from .tracked_secrets import (
    async_create_sops_manager,
    create_tracked_secrets_issue_from_error,
    format_tracked_paths,
)

_LOGGER = logging.getLogger(__name__)

_WEBHOOK_PAYLOAD_URL = "webhook_payload_url"


def _validate_remote_settings(user_input: dict[str, Any]) -> dict[str, str]:
    """Validate remote authentication settings shared by setup and options."""
    errors: dict[str, str] = {}
    remote_url = user_input.get(CONF_REMOTE_URL, "").strip()
    auth_method = user_input.get(CONF_AUTH_METHOD, AUTH_NONE)
    secret = user_input.get(CONF_WEBHOOK_SECRET, "")
    if secret and not is_valid_webhook_secret(secret):
        errors["base"] = "invalid_webhook_secret"
    elif secret and not remote_url:
        errors["base"] = "webhook_requires_remote"

    if not remote_url:
        return errors

    if remote_url.startswith("http://"):
        # Plain HTTP exposes tokens and configuration contents, so it is only
        # accepted for self-hosted servers inside the local network (#91).
        if not is_local_http_remote_url(remote_url):
            errors["base"] = "http_requires_local_host"
            return errors
    elif not remote_url.startswith(("https://", "git@", "ssh://")):
        errors["base"] = "invalid_remote_url"
        return errors

    if auth_method == AUTH_TOKEN:
        if not remote_url.startswith(("https://", "http://")):
            errors["base"] = "token_requires_https"
        elif not user_input.get(CONF_AUTH_TOKEN, "").strip():
            errors["base"] = "token_required"
        elif not user_input.get(
            CONF_AUTH_USERNAME, DEFAULT_TOKEN_AUTH_USERNAME
        ).strip():
            errors["base"] = "auth_username_required"
    elif auth_method == AUTH_SSH:
        ssh_key = user_input.get(CONF_SSH_KEY_PATH, "")
        if ssh_key and not Path(ssh_key).is_file():
            errors["base"] = "ssh_key_not_found"

    return errors


def _normalize_remote_settings(user_input: dict[str, Any]) -> dict[str, Any]:
    """Normalize auth data and discard a username when token auth is unused."""
    normalized = dict(user_input)
    normalized.pop(_WEBHOOK_PAYLOAD_URL, None)
    remote_url = normalized.get(CONF_REMOTE_URL, "").strip()
    auth_method = normalized.get(CONF_AUTH_METHOD, AUTH_NONE)
    normalized[CONF_REMOTE_URL] = remote_url

    if auth_method == AUTH_TOKEN and remote_url:
        normalized[CONF_AUTH_TOKEN] = normalized.get(
            CONF_AUTH_TOKEN, ""
        ).strip()
        normalized[CONF_AUTH_USERNAME] = normalized.get(
            CONF_AUTH_USERNAME, DEFAULT_TOKEN_AUTH_USERNAME
        ).strip()
    else:
        normalized.pop(CONF_AUTH_USERNAME, None)

    return normalized


def _conversation_agent_selector(
    hass: HomeAssistant, agent_id: str
) -> ConversationAgentSelector | ConstantSelector:
    """Show an agent picker when Home Assistant can populate it."""
    if hass.services.has_service("conversation", "process"):
        return ConversationAgentSelector()
    return ConstantSelector(
        {
            "value": agent_id,
            "label": "Set up a Home Assistant conversation agent to choose one here.",
            "translation_key": "conversation_unavailable.options",
        }
    )


def _flatten_form(user_input: dict[str, Any]) -> dict[str, Any]:
    """Unpack form sections while keeping config entry data flat."""
    values = dict(user_input)
    for name in (
        "local_commits",
        "remote_connection",
        "github_webhook",
        "polling",
        "sync",
        "maintenance",
    ):
        values.update(values.pop(name, {}))
    return values


def _remote_sections(
    hass: HomeAssistant, identifier: str, current: Mapping[str, Any]
) -> dict[Any, Any]:
    """Build the same remote and webhook sections for setup and options."""
    payload_url = webhook_url(hass, identifier)
    webhook_fields = {
        vol.Optional(_WEBHOOK_PAYLOAD_URL, default=payload_url): ConstantSelector(
            {"value": payload_url}
        ),
        vol.Optional(
            CONF_WEBHOOK_SECRET,
            default=current.get(CONF_WEBHOOK_SECRET, ""),
        ): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        ),
    }
    return {
        vol.Required("remote_connection"): section(
            vol.Schema(
                {
                    vol.Optional(
                        CONF_REMOTE_URL,
                        default=current.get(CONF_REMOTE_URL, ""),
                    ): str,
                    vol.Optional(
                        CONF_AUTH_METHOD,
                        default=current.get(CONF_AUTH_METHOD, AUTH_NONE),
                    ): vol.In(
                        {
                            AUTH_NONE: "None",
                            AUTH_TOKEN: "Personal Access Token",
                            AUTH_SSH: "SSH Key",
                        }
                    ),
                    vol.Optional(
                        CONF_AUTH_TOKEN,
                        default=current.get(CONF_AUTH_TOKEN, ""),
                    ): str,
                    vol.Optional(
                        CONF_AUTH_USERNAME,
                        default=current.get(
                            CONF_AUTH_USERNAME,
                            DEFAULT_TOKEN_AUTH_USERNAME,
                        ),
                    ): str,
                    vol.Optional(
                        CONF_SSH_KEY_PATH,
                        default=current.get(CONF_SSH_KEY_PATH, ""),
                    ): str,
                }
            )
        ),
        vol.Required("github_webhook"): section(vol.Schema(webhook_fields)),
        vol.Required("polling"): section(
            vol.Schema(
                {
                    vol.Required(
                        CONF_REMOTE_POLLING,
                        default=current.get(CONF_REMOTE_POLLING, True),
                    ): bool,
                    vol.Required(
                        CONF_FETCH_INTERVAL,
                        default=current.get(
                            CONF_FETCH_INTERVAL, DEFAULT_FETCH_INTERVAL
                        ),
                    ): vol.All(int, vol.Range(min=60, max=3600)),
                }
            )
        ),
        vol.Required("sync"): section(
            vol.Schema(
                {
                    vol.Required(
                        CONF_AUTO_PULL,
                        default=current.get(CONF_AUTO_PULL, False),
                    ): bool,
                    vol.Required(
                        CONF_AUTO_PUSH,
                        default=current.get(CONF_AUTO_PUSH, True),
                    ): bool,
                    vol.Required(
                        CONF_PRE_DEPLOY_CHECK,
                        default=current.get(CONF_PRE_DEPLOY_CHECK, False),
                    ): bool,
                    vol.Required(
                        CONF_PRE_DEPLOY_FAIL_OPEN,
                        default=current.get(CONF_PRE_DEPLOY_FAIL_OPEN, False),
                    ): bool,
                }
            )
        ),
    }


def _parse_secrets_files(raw: str) -> list[str] | None:
    """Return the secret file patterns of the form, or None if one is unsafe.

    Patterns are relative to the repository. An absolute pattern or one with
    a ``..`` component could reach files outside of it.
    """
    patterns = [
        line.strip()
        for line in raw.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    for pattern in patterns:
        posix = PurePosixPath(pattern.replace("\\", "/"))
        if (
            posix.is_absolute()
            or PureWindowsPath(pattern).drive
            or ".." in posix.parts
        ):
            return None
    return patterns or list(DEFAULT_SOPS_SECRETS_FILES)


def _age_recipient_of(secret_key: str) -> str | None:
    """Return the recipient of an age secret key, or None if it is invalid."""
    try:
        return age_secret_to_recipient(secret_key)
    except SopsConfigError:
        return None


# Confirms that local secret files replace the encrypted copies on enabling
_SOPS_REPLACE_ENCRYPTED = "sops_replace_encrypted"

# Opens the sops download step instead of saving the SOPS form
_SOPS_DOWNLOAD = "sops_download"
# Confirms the download of the pinned sops release
_SOPS_DOWNLOAD_CONFIRM = "sops_download_confirm"

# What an entry that never stored a SOPS setting uses.
_SOPS_DEFAULTS: dict[str, Any] = {
    CONF_SOPS_ENABLED: False,
    CONF_SOPS_AGE_KEY: "",
    CONF_SOPS_AGE_RECIPIENT: "",
    CONF_SOPS_SECRETS_FILES: list(DEFAULT_SOPS_SECRETS_FILES),
    CONF_SOPS_BINARY_PATH: "",
}


class GitHaPpensConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for git-ha-ppens."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step: repository settings."""
        errors: dict[str, str] = {}

        if user_input is not None:
            repo_path = user_input[CONF_REPO_PATH]

            # Validate path exists
            if not Path(repo_path).is_dir():
                errors["base"] = "path_not_found"
            else:
                # Check git is installed
                git_manager = GitManager(repo_path)
                if not await git_manager.is_git_installed():
                    errors["base"] = "git_not_installed"
                else:
                    self._data.update(user_input)
                    return await self.async_step_commit_settings()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_REPO_PATH, default=self.hass.config.config_dir
                    ): str,
                    vol.Required(CONF_GIT_USER, default=""): str,
                    vol.Required(CONF_GIT_EMAIL, default=""): str,
                }
            ),
            errors=errors,
        )

    async def async_step_commit_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle auto-commit configuration."""
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_remote()

        return self.async_show_form(
            step_id="commit_settings",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AUTO_COMMIT, default=True): bool,
                    vol.Required(
                        CONF_COMMIT_INTERVAL,
                        default=DEFAULT_COMMIT_INTERVAL,
                    ): vol.All(int, vol.Range(min=30, max=86400)),
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=DEFAULT_SCAN_INTERVAL,
                    ): vol.All(int, vol.Range(min=10, max=3600)),
                    vol.Required(
                        CONF_AI_COMMIT_MESSAGES, default=False
                    ): bool,
                    vol.Optional(
                        CONF_AI_AGENT_ID, default=""
                    ): _conversation_agent_selector(self.hass, ""),
                }
            ),
        )

    async def async_step_remote(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle remote configuration (optional)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            user_input = _flatten_form(user_input)
            errors = _validate_remote_settings(user_input)

            if not errors:
                self._data.update(_normalize_remote_settings(user_input))
                self._data[CONF_WEBHOOK_ID] = self.flow_id
                # Set defaults for missing optional fields
                self._data.setdefault(CONF_REMOTE_URL, "")
                self._data.setdefault(CONF_AUTH_METHOD, AUTH_NONE)
                self._data.setdefault(CONF_AUTH_TOKEN, "")
                self._data.setdefault(CONF_SSH_KEY_PATH, "")

                # Prevent duplicate entries for the same path
                await self.async_set_unique_id(self._data[CONF_REPO_PATH])
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=f"git-ha-ppens ({self._data[CONF_REPO_PATH]})",
                    data=self._data,
                )

        return self.async_show_form(
            step_id="remote",
            data_schema=vol.Schema(
                _remote_sections(self.hass, self.flow_id, self._data)
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> GitHaPpensOptionsFlow:
        """Return the options flow handler."""
        return GitHaPpensOptionsFlow(config_entry)


class GitHaPpensOptionsFlow(OptionsFlow):
    """Handle options flow for git-ha-ppens."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        """Initialize options flow."""
        self._config_entry = config_entry
        self._restore_preview: RestorePreview | None = None
        self._restore_source_step = "restore_recent"
        # Settings with a generated key, from the sops step until it is saved
        self._generated_sops_data: dict[str, Any] | None = None
        # Settings that replace encrypted copies, until that is confirmed
        self._pending_sops_data: dict[str, Any] | None = None
        # The submitted form, the entry's settings and the files to replace,
        # as they were when the confirmation was asked
        self._pending_sops_input: dict[str, Any] = {}
        self._pending_sops_settings: dict[str, Any] = {}
        self._pending_sops_check: SidecarCheck | None = None
        self._sops_replaced_files = ""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show menu with options categories."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["general", "gitignore", "restore", "signing", "sops"],
        )

    async def async_step_signing(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage optional SSH commit signing (#85).

        The checks only run when the user turns signing on, so entries that
        never open this step are not affected in any way.
        """
        errors: dict[str, str] = {}
        current = self._config_entry.data
        if user_input is not None:
            enabled = bool(user_input.get(CONF_COMMIT_SIGNING, False))
            key_path = str(user_input.get(CONF_SIGNING_KEY_PATH, "")).strip()
            if enabled:
                git_manager = GitManager(current[CONF_REPO_PATH])
                error = await git_manager.validate_ssh_signing_key(key_path)
                if error is not None:
                    errors["base"] = error
            if not errors:
                signing_data = {
                    CONF_COMMIT_SIGNING: enabled,
                    CONF_SIGNING_KEY_PATH: key_path,
                }
                # Like the general options, settings live in entry.data and
                # the update listener reloads the entry.
                self.hass.config_entries.async_update_entry(
                    self._config_entry, data={**current, **signing_data}
                )
                return self.async_create_entry(title="", data=signing_data)

        defaults = user_input or current
        return self.async_show_form(
            step_id="signing",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_COMMIT_SIGNING,
                        default=defaults.get(
                            CONF_COMMIT_SIGNING, DEFAULT_COMMIT_SIGNING
                        ),
                    ): bool,
                    vol.Optional(
                        CONF_SIGNING_KEY_PATH,
                        default=defaults.get(CONF_SIGNING_KEY_PATH, ""),
                    ): str,
                }
            ),
            errors=errors,
        )

    async def async_step_sops(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage SOPS encryption of secret files.

        Settings live in entry.data, and a change reloads the entry, whose
        Git manager then encrypts the secrets before every commit. Disabling
        stores only the flag: the key stays, and no file is decrypted,
        deleted or tracked.
        """
        # Only a submitted form holds the field.
        if user_input is None or CONF_SOPS_ENABLED not in user_input:
            return self._async_show_sops_form()
        # Downloading sops saves nothing of this form.
        if user_input.get(_SOPS_DOWNLOAD, False):
            return self._async_show_sops_download()

        current = self._config_entry.data
        if not user_input[CONF_SOPS_ENABLED]:
            if not current.get(CONF_SOPS_ENABLED, False):
                return self._async_finish_sops()
            return self._async_save_sops({CONF_SOPS_ENABLED: False})

        errors, values = await self._async_validate_sops(user_input)
        if errors:
            return self._async_show_sops_form(errors, user_input)

        enabling = not current.get(CONF_SOPS_ENABLED, False)
        stored_key = str(current.get(CONF_SOPS_AGE_KEY, "")).strip()
        old_recipient = _age_recipient_of(stored_key)
        key_changed = (
            old_recipient is not None
            and values[CONF_SOPS_AGE_RECIPIENT] != old_recipient
        )
        # A stored key that cannot decrypt the sidecars cannot rotate them; a
        # key that decrypts all of them replaces it and revokes it.
        new_key_check: SidecarCheck | None = None
        if key_changed:
            stored_key_check = await self._async_check_sidecars(values, stored_key)
            if stored_key_check.undecryptable:
                new_key_check = await self._async_check_sidecars(
                    values, values[CONF_SOPS_AGE_KEY]
                )
                if new_key_check.undecryptable:
                    new_key_check = None
            # Only a running SOPS manager can re-encrypt the sidecars.
            if enabling and new_key_check is None:
                return self._async_show_sops_form(
                    {CONF_SOPS_AGE_KEY: "sops_key_change_requires_enabled"},
                    user_input,
                )

        if enabling:
            return await self._async_enable_sops(values, user_input, new_key_check)
        if key_changed and new_key_check is None:
            return await self._async_rotate_sops_key(values, user_input)
        return await self._async_store_sops(values, user_input)

    async def _async_new_sops_manager(
        self, values: dict[str, Any], secret_key: str
    ) -> SopsManager:
        """Return a manager for settings that are not stored yet."""
        sops_manager = await async_create_sops_manager(
            self.hass,
            {
                **self._config_entry.data,
                **values,
                CONF_SOPS_AGE_KEY: secret_key,
                CONF_SOPS_AGE_RECIPIENT: "",
            },
        )
        assert sops_manager is not None  # values enable SOPS
        return sops_manager

    async def _async_check_sidecars(
        self, values: dict[str, Any], secret_key: str
    ) -> SidecarCheck:
        """Check the configured sidecars with a key; no file is written."""
        sops_manager = await self._async_new_sops_manager(values, secret_key)
        return await sops_manager.check_sidecars()

    async def _async_find_unencryptable_secret(
        self, values: dict[str, Any]
    ) -> str | None:
        """Return why a configured secret cannot be encrypted, or None."""
        sops_manager = await self._async_new_sops_manager(
            values, values[CONF_SOPS_AGE_KEY]
        )
        try:
            problem = await sops_manager.find_unencryptable_secret()
        except SopsError as err:
            problem = str(err)
        if problem is None:
            return None
        _LOGGER.warning("SOPS cannot encrypt a secret file: %s", problem)
        return " ".join(problem.split()).replace("`", "'")

    async def _async_enable_sops(
        self,
        values: dict[str, Any],
        user_input: dict[str, Any],
        check: SidecarCheck | None,
    ) -> ConfigFlowResult:
        """Enable SOPS unless that would replace sidecars unasked.

        Sidecars in the repository, for example from another instance, need
        the key they were encrypted for. A secret file that differs from its
        sidecar replaces it on the next commit, so that is confirmed first.
        """
        # A value SOPS would change keeps its secret out of every later
        # commit, so it is refused here, where it can be fixed right away.
        problem = await self._async_find_unencryptable_secret(values)
        if problem is not None:
            return self._async_show_sops_form(
                {"base": "sops_value_would_change"},
                user_input,
                {"details": problem},
            )
        if check is None:
            check = await self._async_check_sidecars(
                values, values[CONF_SOPS_AGE_KEY]
            )
        if not values[CONF_SOPS_AGE_KEY]:
            if check.sidecars:
                return self._async_show_sops_form(
                    {"base": "sops_existing_sidecars_need_key"}, user_input
                )
            secret_key, recipient = generate_age_keypair()
            self._generated_sops_data = {
                **values,
                CONF_SOPS_AGE_KEY: secret_key,
                CONF_SOPS_AGE_RECIPIENT: recipient,
            }
            return self._async_show_sops_key_generated()
        if check.undecryptable:
            return self._async_show_sops_form(
                {CONF_SOPS_AGE_KEY: "sops_key_cannot_decrypt"}, user_input
            )
        if check.differing:
            self._pending_sops_settings = {
                key: self._config_entry.data.get(key, default)
                for key, default in _SOPS_DEFAULTS.items()
            }
            return self._async_ask_sops_replacement(values, user_input, check)
        return await self._async_store_sops(values, user_input)

    def _async_ask_sops_replacement(
        self,
        values: dict[str, Any],
        user_input: dict[str, Any],
        check: SidecarCheck,
    ) -> ConfigFlowResult:
        """Keep the settings until the differing files are confirmed."""
        self._pending_sops_data = values
        self._pending_sops_input = user_input
        self._pending_sops_check = check
        self._sops_replaced_files = format_tracked_paths(check.differing)
        return self._async_show_sops_replace_secrets()

    def _async_show_sops_replace_secrets(self) -> ConfigFlowResult:
        """Ask whether local secret files replace their encrypted copies."""
        return self.async_show_form(
            step_id="sops_replace_secrets",
            data_schema=vol.Schema(
                {vol.Required(_SOPS_REPLACE_ENCRYPTED, default=False): bool}
            ),
            description_placeholders={"files": self._sops_replaced_files},
        )

    async def async_step_sops_replace_secrets(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enable SOPS once the user confirmed the local secret files."""
        if self._pending_sops_data is None:
            return self._async_show_sops_form()
        if user_input is None or _SOPS_REPLACE_ENCRYPTED not in user_input:
            return self._async_show_sops_replace_secrets()
        values, self._pending_sops_data = self._pending_sops_data, None
        # A secret or sidecar may have changed while the step was open.
        check = (
            await self._async_check_sidecars(values, values[CONF_SOPS_AGE_KEY])
            if user_input[_SOPS_REPLACE_ENCRYPTED]
            else None
        )
        # Another flow may have changed the settings meanwhile.
        if self._sops_changes(self._pending_sops_settings):
            return self._async_show_sops_form({"base": "sops_settings_changed"})
        if check is None:
            return self.async_abort(
                reason="sops_replace_not_confirmed",
                description_placeholders={"files": self._sops_replaced_files},
            )
        if check.undecryptable:
            return self._async_show_sops_form(
                {CONF_SOPS_AGE_KEY: "sops_key_cannot_decrypt"},
                self._pending_sops_input,
            )
        confirmed = self._pending_sops_check
        if check.differing and (
            check.differing != confirmed.differing
            or check.differing_digests != confirmed.differing_digests
        ):
            return self._async_ask_sops_replacement(
                values, self._pending_sops_input, check
            )
        # Before storing: the reload reads what was last in sync.
        sops_manager = await self._async_new_sops_manager(
            values, values[CONF_SOPS_AGE_KEY]
        )
        await sops_manager.prefer_plaintext(check.differing)
        return await self._async_store_sops(values, self._pending_sops_input)

    async def _async_validate_sops(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, str], dict[str, Any]]:
        """Check a form that enables SOPS; return field errors and settings.

        An empty key field keeps the stored key. Without a stored key the
        returned key is empty. The recipient
        follows from the key; one the user entered must match it.
        """
        current = self._config_entry.data
        errors: dict[str, str] = {}

        secrets_files = _parse_secrets_files(
            str(user_input.get(CONF_SOPS_SECRETS_FILES, ""))
        )
        if secrets_files is None:
            errors[CONF_SOPS_SECRETS_FILES] = "sops_secrets_files_invalid"

        binary_path = str(user_input.get(CONF_SOPS_BINARY_PATH, "")).strip()
        # Without sops every commit would fail once encryption is on.
        if (
            binary_path
            or not current.get(CONF_SOPS_ENABLED, False)
            or binary_path != str(current.get(CONF_SOPS_BINARY_PATH, "")).strip()
        ):
            try:
                await self.hass.async_add_executor_job(
                    find_sops_binary, binary_path, self._sops_storage_dir()
                )
            except SopsBinaryNotFoundError:
                if binary_path:
                    errors[CONF_SOPS_BINARY_PATH] = "sops_binary_path_invalid"
                else:
                    errors["base"] = "sops_binary_not_found"

        stored_key = str(current.get(CONF_SOPS_AGE_KEY, "")).strip()
        secret_key = str(user_input.get(CONF_SOPS_AGE_KEY, "")).strip() or stored_key
        recipient = ""
        if secret_key and not validate_age_secret_key(secret_key):
            errors[CONF_SOPS_AGE_KEY] = "invalid_age_secret_key"
        elif secret_key:
            recipient = age_secret_to_recipient(secret_key)

        # The form shows the stored recipient; left as it is, it follows the key.
        entered_recipient = str(user_input.get(CONF_SOPS_AGE_RECIPIENT, "")).strip()
        if entered_recipient and entered_recipient != str(
            current.get(CONF_SOPS_AGE_RECIPIENT, "")
        ).strip():
            if not validate_age_recipient(entered_recipient):
                errors[CONF_SOPS_AGE_RECIPIENT] = "invalid_age_recipient"
            elif (
                CONF_SOPS_AGE_KEY not in errors
                and entered_recipient.lower() != recipient
            ):
                errors[CONF_SOPS_AGE_RECIPIENT] = "sops_recipient_mismatch"

        return errors, {
            CONF_SOPS_ENABLED: True,
            CONF_SOPS_AGE_KEY: secret_key,
            CONF_SOPS_AGE_RECIPIENT: recipient,
            CONF_SOPS_SECRETS_FILES: secrets_files,
            CONF_SOPS_BINARY_PATH: binary_path,
        }

    def _async_show_sops_form(
        self,
        errors: dict[str, str] | None = None,
        user_input: dict[str, Any] | None = None,
        placeholders: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Show the SOPS settings; the age key field always starts empty."""
        current = self._config_entry.data
        values = user_input or {}

        def _suggested(key: str, stored: str) -> dict[str, str]:
            return {"suggested_value": values.get(key, stored)}

        stored_files = current.get(CONF_SOPS_SECRETS_FILES, DEFAULT_SOPS_SECRETS_FILES)
        return self.async_show_form(
            step_id="sops",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SOPS_ENABLED,
                        default=values.get(
                            CONF_SOPS_ENABLED, current.get(CONF_SOPS_ENABLED, False)
                        ),
                    ): bool,
                    vol.Optional(CONF_SOPS_AGE_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Optional(
                        CONF_SOPS_AGE_RECIPIENT,
                        description=_suggested(
                            CONF_SOPS_AGE_RECIPIENT,
                            current.get(CONF_SOPS_AGE_RECIPIENT, ""),
                        ),
                    ): str,
                    vol.Optional(
                        CONF_SOPS_SECRETS_FILES,
                        description=_suggested(
                            CONF_SOPS_SECRETS_FILES, "\n".join(stored_files)
                        ),
                    ): TextSelector(TextSelectorConfig(multiline=True)),
                    vol.Optional(
                        CONF_SOPS_BINARY_PATH,
                        description=_suggested(
                            CONF_SOPS_BINARY_PATH,
                            current.get(CONF_SOPS_BINARY_PATH, ""),
                        ),
                    ): str,
                    vol.Optional(_SOPS_DOWNLOAD, default=False): bool,
                }
            ),
            errors=errors or {},
            description_placeholders={"details": "", **(placeholders or {})},
        )

    def _sops_storage_dir(self) -> Path:
        """Return the integration's .storage folder, home of a downloaded sops."""
        return Path(self.hass.config.path(".storage", DOMAIN))

    def _async_show_sops_download(
        self, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Ask to download the pinned sops release; downloads nothing."""
        asset = sops_download_asset()
        if asset is None:
            return self.async_abort(reason="sops_download_unsupported")
        return self.async_show_form(
            step_id="sops_download",
            data_schema=vol.Schema(
                {vol.Required(_SOPS_DOWNLOAD_CONFIRM, default=False): bool}
            ),
            description_placeholders={
                "version": SOPS_DOWNLOAD_VERSION,
                "host": str(URL(asset.url).host),
                "url": asset.url,
                "size": f"{asset.size / 1_000_000:.1f} MB",
            },
            errors=errors or {},
        )

    async def async_step_sops_download(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Download the pinned sops release once the user confirmed it.

        This is the only place that downloads sops. Nothing else is saved; a
        failed download leaves no file behind.
        """
        if user_input is None or _SOPS_DOWNLOAD_CONFIRM not in user_input:
            return self._async_show_sops_download()
        if not user_input[_SOPS_DOWNLOAD_CONFIRM]:
            return self.async_abort(reason="sops_download_not_confirmed")
        if sops_download_asset() is None:
            return self.async_abort(reason="sops_download_unsupported")
        try:
            path = await download_sops(
                async_get_clientsession(self.hass), self._sops_storage_dir()
            )
        except SopsChecksumMismatchError as err:
            _LOGGER.error("Downloaded sops was discarded: %s", err)
            return self._async_show_sops_download({"base": "sops_download_checksum"})
        except SopsDownloadError as err:
            _LOGGER.error("Could not download sops: %s", err)
            return self._async_show_sops_download({"base": "sops_download_failed"})
        # The lookup logs why it does not use the copy.
        if (
            await self.hass.async_add_executor_job(
                verified_downloaded_sops, self._sops_storage_dir()
            )
            is None
        ):
            return self._async_show_sops_download({"base": "sops_download_unusable"})
        return self.async_abort(
            reason="sops_download_complete",
            description_placeholders={
                "version": SOPS_DOWNLOAD_VERSION,
                "path": str(path),
            },
        )

    def _async_show_sops_key_generated(self) -> ConfigFlowResult:
        """Show the generated key pair.

        The key appears on this step only, while it is open: reloading the
        page fetches the step, and so the key, again. Once the step is
        submitted, the flow no longer holds the key.
        """
        data = self._generated_sops_data or {}
        return self.async_show_form(
            step_id="sops_key_generated",
            data_schema=vol.Schema({}),
            description_placeholders={
                "secret_key": data.get(CONF_SOPS_AGE_KEY, ""),
                "recipient": data.get(CONF_SOPS_AGE_RECIPIENT, ""),
            },
        )

    async def async_step_sops_key_generated(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Enable SOPS with the generated key pair once it was shown."""
        if self._generated_sops_data is None:
            return self._async_show_sops_form()
        if user_input is None:
            return self._async_show_sops_key_generated()
        values, self._generated_sops_data = self._generated_sops_data, None
        # Another flow may have stored a key while this one showed its key.
        if str(self._config_entry.data.get(CONF_SOPS_AGE_KEY, "")).strip():
            return self._async_show_sops_form({"base": "sops_key_already_stored"})
        return self._async_save_sops(values)

    def _sops_changes(self, values: dict[str, Any]) -> dict[str, Any]:
        """Return the settings that differ from what the entry uses now."""

        def _comparable(value: Any) -> Any:
            return list(value) if isinstance(value, (list, tuple)) else value

        current = self._config_entry.data
        return {
            key: value
            for key, value in values.items()
            if _comparable(current.get(key, _SOPS_DEFAULTS[key])) != _comparable(value)
        }

    async def _async_store_sops(
        self, values: dict[str, Any], user_input: dict[str, Any]
    ) -> ConfigFlowResult:
        """Save settings, first revoking a stored key they replace.

        Only a stored key that cannot decrypt every sidecar gets here with
        another key; a usable one is rotated instead. With SOPS running this
        holds the Git lock until the new key is stored.
        """
        stored_key = str(self._config_entry.data.get(CONF_SOPS_AGE_KEY, "")).strip()
        stored_recipient = _age_recipient_of(stored_key)
        if stored_recipient in (None, values.get(CONF_SOPS_AGE_RECIPIENT)):
            return self._async_save_sops(values)

        coordinator = self._sops_coordinator()
        if coordinator is None:
            sops_manager = await self._async_new_sops_manager(values, stored_key)
            lock = contextlib.nullcontext()
        else:
            # The revocation uses the patterns and binary of the running manager.
            if self._sops_changes(values).keys() & {
                CONF_SOPS_SECRETS_FILES,
                CONF_SOPS_BINARY_PATH,
            }:
                return self._async_show_sops_form(
                    {"base": "sops_rotation_with_other_changes"}, user_input
                )
            sops_manager = coordinator.git_manager.sops_manager
            lock = coordinator.git_lock

        async with lock:
            try:
                await sops_manager.replace_unusable_key(
                    values[CONF_SOPS_AGE_KEY], values[CONF_SOPS_AGE_RECIPIENT]
                )
            except SopsError as err:
                _LOGGER.error("Could not change the age key, nothing was changed: %s", err)
                return self._async_show_sops_form(
                    {"base": "sops_rotation_failed"}, user_input
                )
            return self._async_save_sops(values)

    def _async_save_sops(self, values: dict[str, Any]) -> ConfigFlowResult:
        """Store changed settings; the update listener then reloads the entry."""
        changes = self._sops_changes(values)
        if changes:
            self.hass.config_entries.async_update_entry(
                self._config_entry, data={**self._config_entry.data, **changes}
            )
        return self._async_finish_sops()

    def _async_finish_sops(self) -> ConfigFlowResult:
        """Close the flow without changing the options.

        The settings live in entry.data. Unchanged options keep the key out of
        them, and an unchanged form does not reload the entry.
        """
        return self.async_create_entry(
            title="", data=dict(self._config_entry.options)
        )

    def _sops_coordinator(self) -> GitHaPpensCoordinator | None:
        """Return the loaded coordinator if its Git manager uses SOPS."""
        runtime = self.hass.data.get(DOMAIN, {}).get(self._config_entry.entry_id)
        coordinator = runtime.get("coordinator") if isinstance(runtime, dict) else None
        if coordinator is None or coordinator.git_manager.sops_manager is None:
            return None
        return coordinator

    async def _async_rotate_sops_key(
        self, values: dict[str, Any], user_input: dict[str, Any]
    ) -> ConfigFlowResult:
        """Re-encrypt the sidecars for a new key, store the key, commit them.

        Runs under the Git lock, so no commit or pull runs in between; the
        reload the stored key triggers waits for the lock as well. A failed
        rotation is undone by the manager and stores nothing. The key is
        stored right after the rotation, with nothing awaited in between, so
        a cancelled request cannot leave the files on a key that was not
        stored. A failed store rotates them back to the stored key; a failed
        or cancelled commit leaves the rotated files to the next commit.
        """
        # The rotation uses the patterns and binary of the running manager.
        if self._sops_changes(values).keys() & {
            CONF_SOPS_SECRETS_FILES,
            CONF_SOPS_BINARY_PATH,
        }:
            return self._async_show_sops_form(
                {"base": "sops_rotation_with_other_changes"}, user_input
            )
        coordinator = self._sops_coordinator()
        if coordinator is None:
            return self._async_show_sops_form({"base": "sops_not_loaded"}, user_input)
        git_manager = coordinator.git_manager
        sops_manager = git_manager.sops_manager
        stored_key = str(self._config_entry.data[CONF_SOPS_AGE_KEY]).strip()

        async with coordinator.git_lock:
            try:
                await sops_manager.rotate_recipient(
                    values[CONF_SOPS_AGE_KEY], values[CONF_SOPS_AGE_RECIPIENT]
                )
            except SopsError as err:
                _LOGGER.error("Could not change the age key, nothing was changed: %s", err)
                return self._async_show_sops_form(
                    {"base": "sops_rotation_failed"}, user_input
                )

            try:
                self.hass.config_entries.async_update_entry(
                    self._config_entry,
                    data={**self._config_entry.data, **self._sops_changes(values)},
                )
            except Exception as err:  # noqa: BLE001 - any failure must undo the rotation
                # The error may quote the entry data, so only its type is logged.
                _LOGGER.error(
                    "Could not store the new age key (%s); re-encrypting the "
                    "secrets for the stored key",
                    type(err).__name__,
                )
                try:
                    await sops_manager.rotate_recipient(
                        stored_key, age_secret_to_recipient(stored_key)
                    )
                except SopsError as undo_err:
                    _LOGGER.error(
                        "Could not re-encrypt the secrets for the stored age "
                        "key: %s",
                        undo_err,
                    )
                return self._async_show_sops_form(
                    {"base": "sops_rotation_failed"}, user_input
                )

            try:
                await git_manager.commit_protected_secrets(
                    "Auto: re-encrypt secrets for a new age key"
                )
            except GitError as err:
                if not create_tracked_secrets_issue_from_error(
                    self.hass, self._config_entry.entry_id, err
                ):
                    _LOGGER.warning(
                        "The age key was changed, but the re-encrypted secrets "
                        "could not be committed. The next commit includes "
                        "them: %s",
                        err,
                    )
        return self._async_finish_sops()

    async def async_step_restore(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose how to select a historical restore target."""
        return self.async_show_menu(
            step_id="restore",
            menu_options=["restore_recent", "restore_sha"],
        )

    def _restore_runtime(
        self,
    ) -> tuple[GitManager, GitHaPpensCoordinator] | None:
        """Return the loaded manager and coordinator for this entry."""
        entry_data = self.hass.data.get(DOMAIN, {}).get(
            self._config_entry.entry_id
        )
        if not isinstance(entry_data, dict):
            return None
        manager = entry_data.get("git_manager")
        coordinator = entry_data.get("coordinator")
        if not isinstance(manager, GitManager) or not isinstance(
            coordinator, GitHaPpensCoordinator
        ):
            return None
        return manager, coordinator

    @staticmethod
    def _restore_commit_label(commit: CommitInfo) -> str:
        """Return a concise label for a commit selector option."""
        timestamp = dt_util.as_local(commit.timestamp).strftime("%Y-%m-%d %H:%M")
        message = " ".join(commit.message.split())
        if len(message) > 72:
            message = f"{message[:69]}..."
        return f"{commit.hash_short} · {timestamp} · {message}"

    async def _async_show_restore_recent(
        self, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show a selector with the most recent historical commits."""
        runtime = self._restore_runtime()
        options: dict[str, str] = {}
        form_errors = dict(errors or {})
        head_commit = "—"
        if runtime is None:
            form_errors.setdefault("base", "integration_not_loaded")
        else:
            commits = await runtime[0].get_log(RESTORE_HISTORY_LIMIT + 1)
            if commits:
                head_commit = self._escape_markdown(
                    self._restore_commit_label(commits[0])
                )
            options = {
                commit.hash: self._restore_commit_label(commit)
                for commit in commits[1 : RESTORE_HISTORY_LIMIT + 1]
            }
            if not options:
                form_errors.setdefault("base", "no_restore_commits")

        return self.async_show_form(
            step_id="restore_recent",
            data_schema=vol.Schema(
                {vol.Required(CONF_RESTORE_TARGET): vol.In(options)}
            ),
            errors=form_errors,
            description_placeholders={"head_commit": head_commit},
        )

    async def async_step_restore_recent(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select one of the recent historical commits."""
        if user_input is None:
            return await self._async_show_restore_recent()
        self._restore_source_step = "restore_recent"
        return await self._async_prepare_restore(
            user_input[CONF_RESTORE_TARGET]
        )

    async def _async_show_restore_sha(
        self, errors: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show the manual SHA restore form."""
        form_errors = dict(errors or {})
        if self._restore_runtime() is None:
            form_errors.setdefault("base", "integration_not_loaded")
        return self.async_show_form(
            step_id="restore_sha",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_RESTORE_TARGET): TextSelector(
                        TextSelectorConfig(multiline=False)
                    )
                }
            ),
            errors=form_errors,
        )

    async def async_step_restore_sha(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select an older historical commit by SHA."""
        if user_input is None:
            return await self._async_show_restore_sha()
        self._restore_source_step = "restore_sha"
        return await self._async_prepare_restore(
            user_input[CONF_RESTORE_TARGET]
        )

    async def _async_show_restore_source_error(
        self, error: str
    ) -> ConfigFlowResult:
        """Return to the active target selector with an error."""
        if self._restore_source_step == "restore_sha":
            return await self._async_show_restore_sha({"base": error})
        return await self._async_show_restore_recent({"base": error})

    async def _async_prepare_restore(
        self, target_ref: str
    ) -> ConfigFlowResult:
        """Validate a restore target and build its confirmation preview."""
        runtime = self._restore_runtime()
        if runtime is None:
            return await self._async_show_restore_source_error(
                "integration_not_loaded"
            )
        manager, _ = runtime
        try:
            if not await manager.is_worktree_clean():
                raise DirtyWorkingTreeError(
                    "Local changes must be handled before restoring"
                )
            self._restore_preview = await manager.get_restore_preview(target_ref)
        except DirtyWorkingTreeError:
            return await self._async_show_restore_source_error(
                "dirty_working_tree"
            )
        except InvalidRestoreTargetError as err:
            # The form cannot name the plaintext secrets that refused it.
            if manager.sops_enabled:
                _LOGGER.warning("Restore target refused: %s", err)
            return await self._async_show_restore_source_error(
                "invalid_restore_target"
            )
        except GitError as err:
            _LOGGER.warning("Could not prepare restore preview: %s", err)
            return await self._async_show_restore_source_error(
                "restore_preview_failed"
            )
        return self._async_show_restore_confirm()

    @staticmethod
    def _escape_markdown(value: str) -> str:
        """Escape repository-provided text embedded in markdown descriptions."""
        escaped = value.replace("\\", "\\\\")
        for character in ("`", "*", "_", "[", "]", "<", ">"):
            escaped = escaped.replace(character, f"\\{character}")
        return escaped

    @staticmethod
    def _format_restore_preview(preview: RestorePreview) -> dict[str, str]:
        """Build bounded description placeholders for the confirmation form."""
        commits = preview.commits[:RESTORE_PREVIEW_COMMIT_LIMIT]
        commit_lines = [
            f"- `{commit.hash_short}` "
            f"{GitHaPpensOptionsFlow._escape_markdown(commit.message)}"
            for commit in commits
        ]
        remaining_commits = len(preview.commits) - len(commits)
        if remaining_commits:
            commit_lines.append(f"- … (+{remaining_commits})")

        files = preview.changed_files[:RESTORE_PREVIEW_FILE_LIMIT]
        file_lines = []
        for change in files:
            path = GitHaPpensOptionsFlow._escape_markdown(change.path)
            if change.old_path is not None:
                old_path = GitHaPpensOptionsFlow._escape_markdown(
                    change.old_path
                )
                path = f"{old_path} → {path}"
            file_lines.append(f"- `{change.status}` {path}")
        remaining_files = len(preview.changed_files) - len(files)
        if remaining_files:
            file_lines.append(f"- … (+{remaining_files})")

        return {
            "target_hash": preview.target.hash_short,
            "target_message": GitHaPpensOptionsFlow._escape_markdown(
                preview.target.message
            ),
            "target_author": GitHaPpensOptionsFlow._escape_markdown(
                preview.target.author
            ),
            "target_time": dt_util.as_local(preview.target.timestamp).strftime(
                "%Y-%m-%d %H:%M:%S %Z"
            ),
            "commit_count": str(len(preview.commits)),
            "commits": "\n".join(commit_lines) or "—",
            "file_count": str(len(preview.changed_files)),
            "files": "\n".join(file_lines) or "—",
            "additions": str(preview.additions),
            "deletions": str(preview.deletions),
            "binary_files": str(preview.binary_files),
        }

    def _async_show_restore_confirm(
        self,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Show the destructive restore confirmation form."""
        if self._restore_preview is None:
            return self.async_abort(reason="restore_preview_missing")

        runtime = self._restore_runtime()
        remote_configured = bool(runtime and runtime[1].remote_configured)
        schema: dict[Any, Any] = {
            vol.Required(CONF_RESTORE_CONFIRM, default=False): bool
        }
        if remote_configured:
            schema[
                vol.Required(
                    CONF_RESTORE_PUSH,
                    default=self._config_entry.data.get(CONF_AUTO_PUSH, True),
                )
            ] = bool

        return self.async_show_form(
            step_id="restore_confirm",
            data_schema=vol.Schema(schema),
            errors=errors or {},
            description_placeholders=self._format_restore_preview(
                self._restore_preview
            ),
        )

    async def async_step_restore_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Execute a confirmed historical snapshot restore."""
        if user_input is None:
            return self._async_show_restore_confirm()
        if not user_input[CONF_RESTORE_CONFIRM]:
            return self._async_show_restore_confirm(
                {CONF_RESTORE_CONFIRM: "confirm_restore"}
            )
        if self._restore_preview is None:
            return self.async_abort(reason="restore_preview_missing")
        runtime = self._restore_runtime()
        if runtime is None:
            return self._async_show_restore_confirm(
                {"base": "integration_not_loaded"}
            )

        coordinator = runtime[1]
        try:
            result = await coordinator.async_restore_snapshot(
                self._restore_preview.target.hash,
                self._restore_preview.source_head,
                push=bool(user_input.get(CONF_RESTORE_PUSH, False)),
            )
        except DirtyWorkingTreeError:
            return await self._async_show_restore_source_error(
                "dirty_working_tree"
            )
        except StaleRestorePreviewError:
            return await self._async_show_restore_source_error(
                "stale_restore_preview"
            )
        except InvalidRestoreTargetError as err:
            # The form cannot name the plaintext secrets that refused it.
            if coordinator.git_manager.sops_enabled:
                _LOGGER.warning("Restore target refused: %s", err)
            return await self._async_show_restore_source_error(
                "invalid_restore_target"
            )
        except RestoreValidationError as err:
            _LOGGER.warning("Restore validation failed: %s", "; ".join(err.errors))
            return self._async_show_restore_confirm(
                {"base": "restore_validation_failed"}
            )
        except GitError as err:
            _LOGGER.error("Restore failed: %s", err)
            return self._async_show_restore_confirm({"base": "restore_failed"})

        placeholders = {
            "target_hash": result.restore.target.hash_short,
            "restore_hash": result.restore.commit.hash_short,
        }
        if result.push_error is not None:
            return self.async_abort(
                reason="restore_success_push_failed",
                description_placeholders=placeholders,
            )
        return self.async_abort(
            reason="restore_success",
            description_placeholders=placeholders,
        )

    async def async_step_general(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage general options."""
        errors: dict[str, str] = {}
        if user_input is not None:
            user_input = _flatten_form(user_input)
            errors = _validate_remote_settings(user_input)
            if not errors:
                normalized = _normalize_remote_settings(user_input)
                # Merge options with existing data
                new_data = {**self._config_entry.data, **normalized}
                if CONF_AUTH_USERNAME not in normalized:
                    new_data.pop(CONF_AUTH_USERNAME, None)
                self.hass.config_entries.async_update_entry(
                    self._config_entry, data=new_data
                )
                options = {
                    key: value for key, value in normalized.items()
                    if key != CONF_WEBHOOK_SECRET
                }
                return self.async_create_entry(title="", data=options)

        current = self._config_entry.data

        return self.async_show_form(
            step_id="general",
            data_schema=vol.Schema(
                {
                    vol.Required("local_commits"): section(
                        vol.Schema(
                            {
                                vol.Required(
                                    CONF_GIT_USER,
                                    default=current.get(CONF_GIT_USER, ""),
                                ): str,
                                vol.Required(
                                    CONF_GIT_EMAIL,
                                    default=current.get(CONF_GIT_EMAIL, ""),
                                ): str,
                                vol.Required(
                                    CONF_SCAN_INTERVAL,
                                    default=current.get(
                                        CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
                                    ),
                                ): vol.All(int, vol.Range(min=10, max=3600)),
                                vol.Required(
                                    CONF_AUTO_COMMIT,
                                    default=current.get(CONF_AUTO_COMMIT, True),
                                ): bool,
                                vol.Required(
                                    CONF_COMMIT_INTERVAL,
                                    default=current.get(
                                        CONF_COMMIT_INTERVAL, DEFAULT_COMMIT_INTERVAL
                                    ),
                                ): vol.All(int, vol.Range(min=30, max=86400)),
                                vol.Required(
                                    CONF_AI_COMMIT_MESSAGES,
                                    default=current.get(CONF_AI_COMMIT_MESSAGES, False),
                                ): bool,
                                vol.Optional(
                                    CONF_AI_AGENT_ID,
                                    default=current.get(CONF_AI_AGENT_ID, ""),
                                ): _conversation_agent_selector(
                                    self.hass, current.get(CONF_AI_AGENT_ID, "")
                                ),
                            }
                        ),
                        {"collapsed": True},
                    ),
                    **_remote_sections(
                        self.hass,
                        current.get(CONF_WEBHOOK_ID, self._config_entry.entry_id),
                        current,
                    ),
                    vol.Required("maintenance"): section(
                        vol.Schema(
                            {
                                vol.Required(
                                    CONF_AUTO_GC,
                                    default=current.get(CONF_AUTO_GC, DEFAULT_AUTO_GC),
                                ): bool,
                                vol.Required(
                                    CONF_AUTO_GC_INTERVAL_DAYS,
                                    default=current.get(
                                        CONF_AUTO_GC_INTERVAL_DAYS,
                                        DEFAULT_AUTO_GC_INTERVAL_DAYS,
                                    ),
                                ): vol.All(
                                    int,
                                    vol.Range(
                                        min=AUTO_GC_INTERVAL_MIN_DAYS,
                                        max=AUTO_GC_INTERVAL_MAX_DAYS,
                                    ),
                                ),
                            }
                        ),
                        {"collapsed": True},
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_gitignore(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage .gitignore entries."""
        if user_input is not None:
            gitignore_content = user_input[CONF_GITIGNORE_CONTENT]
            # Normalize line endings
            gitignore_content = gitignore_content.replace("\r\n", "\n")

            # Store custom flag in config entry data
            new_data = {
                **self._config_entry.data,
                CONF_GITIGNORE_CUSTOM: True,
            }
            self.hass.config_entries.async_update_entry(
                self._config_entry, data=new_data
            )

            # Write .gitignore to disk
            repo_path = self._config_entry.data[CONF_REPO_PATH]
            await asyncio.to_thread(self._write_gitignore, repo_path, gitignore_content)

            # Apply gitignore rules to git index
            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self._config_entry.entry_id, {}
            )
            git_manager = entry_data.get("git_manager")
            if git_manager:
                try:
                    await git_manager.apply_gitignore()
                except Exception:  # noqa: BLE001
                    _LOGGER.warning("Failed to apply .gitignore changes to git index")

            return self.async_create_entry(title="", data={})

        # Read current .gitignore content from disk
        repo_path = self._config_entry.data[CONF_REPO_PATH]
        current_content = await asyncio.to_thread(self._read_gitignore, repo_path)

        return self.async_show_form(
            step_id="gitignore",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_GITIGNORE_CONTENT,
                        default=current_content,
                    ): TextSelector(TextSelectorConfig(multiline=True)),
                }
            ),
        )

    @staticmethod
    def _read_gitignore(repo_path: str) -> str:
        """Read .gitignore content from disk."""
        gitignore_path = Path(repo_path) / ".gitignore"
        if gitignore_path.exists():
            return gitignore_path.read_text(encoding="utf-8")
        return ""

    @staticmethod
    def _write_gitignore(repo_path: str, content: str) -> None:
        """Write .gitignore content to disk."""
        gitignore_path = Path(repo_path) / ".gitignore"
        if content and not content.endswith("\n"):
            content += "\n"
        gitignore_path.write_text(content, encoding="utf-8")
