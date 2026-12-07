"""Repair lifecycle for plaintext secrets tracked while SOPS is enabled.

SOPS is opt-in. The repair can only appear for entries where it is enabled,
because only then does the Git layer report tracked plaintext secrets.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_REPO_PATH,
    CONF_SOPS_AGE_KEY,
    CONF_SOPS_AGE_RECIPIENT,
    CONF_SOPS_BINARY_PATH,
    CONF_SOPS_ENABLED,
    CONF_SOPS_SECRETS_FILES,
    DEFAULT_SOPS_SECRETS_FILES,
    DOMAIN,
    REPAIR_SOPS_FAILED,
    REPAIR_TRACKED_PLAINTEXT_SECRET,
    sops_failed_issue_id,
    tracked_plaintext_secret_issue_id,
)
from .git_manager import GitError, GitManager, TrackedPlaintextSecretError
from .remote_auth import format_error
from .sops_manager import SopsManager

_LOGGER = logging.getLogger(__name__)

_MAX_LISTED_PATHS = 5


async def async_create_sops_manager(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> SopsManager | None:
    """Build the entry's SOPS manager, or return None if SOPS is disabled."""
    if not data.get(CONF_SOPS_ENABLED, False):
        return None
    storage_dir = Path(hass.config.path(".storage", DOMAIN))
    # The constructor reads the hash cache from disk.
    return await hass.async_add_executor_job(
        lambda: SopsManager(
            repo_path=data[CONF_REPO_PATH],
            age_key=data.get(CONF_SOPS_AGE_KEY, ""),
            age_recipient=data.get(CONF_SOPS_AGE_RECIPIENT, ""),
            custom_binary_path=data.get(CONF_SOPS_BINARY_PATH, ""),
            storage_dir=storage_dir,
            secrets_files=data.get(
                CONF_SOPS_SECRETS_FILES, DEFAULT_SOPS_SECRETS_FILES
            ),
        )
    )


def format_tracked_paths(paths: Sequence[str]) -> str:
    """Return a bounded path list that cannot break the markdown code span."""
    listed = ", ".join(paths[:_MAX_LISTED_PATHS])
    if len(paths) > _MAX_LISTED_PATHS:
        listed += f" (+{len(paths) - _MAX_LISTED_PATHS})"
    return listed.replace("`", "'") or "unknown"


def create_tracked_secrets_issue(
    hass: HomeAssistant,
    entry_id: str,
    paths: Sequence[str],
) -> None:
    """Create a repair offering to stop tracking plaintext secrets."""
    issue_id = tracked_plaintext_secret_issue_id(entry_id)
    if ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None:
        _LOGGER.error(
            "Plaintext secret file(s) are tracked by Git, so nothing is "
            "committed or pulled until this is fixed. A repair has been "
            "created under Settings > System > Repairs: %s",
            ", ".join(paths),
        )
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=REPAIR_TRACKED_PLAINTEXT_SECRET,
        translation_placeholders={"paths": format_tracked_paths(paths)},
        data={"entry_id": entry_id},
    )


def delete_tracked_secrets_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the tracked plaintext secret repair."""
    ir.async_delete_issue(
        hass, DOMAIN, tracked_plaintext_secret_issue_id(entry_id)
    )


def create_tracked_secrets_issue_from_error(
    hass: HomeAssistant,
    entry_id: str,
    err: GitError,
) -> bool:
    """Create the repair when a Git error reports a tracked plaintext secret."""
    if not isinstance(err, TrackedPlaintextSecretError):
        return False
    create_tracked_secrets_issue(hass, entry_id, err.paths)
    return True


async def async_sync_tracked_secrets_issue(
    hass: HomeAssistant,
    entry_id: str,
    git_manager: GitManager,
) -> None:
    """Align the repair with the Git index; only call this with SOPS enabled.

    Called on every coordinator refresh, so commits by the file watcher are
    covered without changing it.
    """
    try:
        paths = await git_manager.get_tracked_plain_secrets()
    except GitError as err:
        _LOGGER.debug("Could not check the index for plaintext secrets: %s", err)
        return
    if paths:
        create_tracked_secrets_issue(hass, entry_id, paths)
    else:
        delete_tracked_secrets_issue(hass, entry_id)


def create_sops_failed_issue(hass: HomeAssistant, entry_id: str, error: str) -> None:
    """Create a repair telling the user that secrets could not be synced."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        sops_failed_issue_id(entry_id),
        is_fixable=False,
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=REPAIR_SOPS_FAILED,
        translation_placeholders={"error": format_error(GitError(error))},
        data={"entry_id": entry_id},
    )


def delete_sops_failed_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the repair for secrets SOPS could not sync."""
    ir.async_delete_issue(hass, DOMAIN, sops_failed_issue_id(entry_id))


def sync_sops_failed_issue(
    hass: HomeAssistant,
    entry_id: str,
    git_manager: GitManager,
) -> None:
    """Align the repair with the Git layer's current SOPS state.

    Called on every coordinator refresh, so every path that encrypts or
    decrypts (file watcher, services, buttons, pull, push fallback, restore)
    is covered without wiring each error handler. No command is run here.
    The messages never hold secret values: SOPS output is redacted and only
    file and key names are reported.
    """
    failure = git_manager.secrets_failure
    issue_exists = (
        ir.async_get(hass).async_get_issue(DOMAIN, sops_failed_issue_id(entry_id))
        is not None
    )
    if failure is None:
        if issue_exists:
            delete_sops_failed_issue(hass, entry_id)
        return
    if not issue_exists:
        _LOGGER.error(
            "Secrets could not be encrypted or decrypted with SOPS. A repair "
            "has been created under Settings > System > Repairs: %s",
            failure,
        )
    create_sops_failed_issue(hass, entry_id, failure)
