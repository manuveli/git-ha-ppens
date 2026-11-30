"""Repair lifecycle for commits that cannot be signed (#85).

Commit signing is opt-in. The repair can only appear for entries where the
user enabled it, because only then does the Git layer record signing failures.
"""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import (
    DOMAIN,
    REPAIR_COMMIT_SIGNING_FAILED,
    commit_signing_failed_issue_id,
)
from .git_manager import GitError, GitManager
from .remote_auth import format_error

_LOGGER = logging.getLogger(__name__)


def create_commit_signing_issue(
    hass: HomeAssistant,
    entry_id: str,
    error: str,
) -> None:
    """Create a repair telling the user that commits cannot be signed."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        commit_signing_failed_issue_id(entry_id),
        is_fixable=False,
        is_persistent=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key=REPAIR_COMMIT_SIGNING_FAILED,
        translation_placeholders={"error": format_error(GitError(error))},
        data={"entry_id": entry_id},
    )


def delete_commit_signing_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the commit signing repair."""
    ir.async_delete_issue(hass, DOMAIN, commit_signing_failed_issue_id(entry_id))


def sync_commit_signing_issue(
    hass: HomeAssistant,
    entry_id: str,
    git_manager: GitManager,
) -> None:
    """Align the repair with the Git layer's current signing state.

    Called on every coordinator refresh, so every commit path (file watcher,
    services, buttons, pull, push fallback, restore) is covered without
    wiring each error handler separately. No Git command is run here.
    """
    failure = git_manager.signing_failure
    issue_exists = (
        ir.async_get(hass).async_get_issue(
            DOMAIN, commit_signing_failed_issue_id(entry_id)
        )
        is not None
    )
    if failure is None:
        if issue_exists:
            delete_commit_signing_issue(hass, entry_id)
        return
    if not issue_exists:
        _LOGGER.error(
            "Commits cannot be signed, so nothing is committed until this is "
            "fixed. A repair has been created under Settings > System > "
            "Repairs: %s",
            failure,
        )
    create_commit_signing_issue(hass, entry_id, failure)
