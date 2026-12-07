"""Repair lifecycle for commits rejected by the repository's Git hooks (#88).

git-ha-ppens runs the repository's own hooks (for example a ``pre-commit``
secret scanner) like any other Git client. When one of them rejects a commit,
the changes stay uncommitted, so the rejection is surfaced as a repair
instead of only an error event.
"""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, REPAIR_COMMIT_HOOK_FAILED, commit_hook_failed_issue_id
from .git_manager import CommitHookFailure, GitError, GitManager
from .remote_auth import format_error

_LOGGER = logging.getLogger(__name__)


def create_commit_hook_issue(
    hass: HomeAssistant,
    entry_id: str,
    failure: CommitHookFailure,
) -> None:
    """Create a repair telling the user that a Git hook rejected a commit."""
    ir.async_create_issue(
        hass,
        DOMAIN,
        commit_hook_failed_issue_id(entry_id),
        is_fixable=False,
        # The failure is only known in memory; after a restart the next
        # commit attempt raises the repair again if the hook still rejects it.
        is_persistent=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=REPAIR_COMMIT_HOOK_FAILED,
        translation_placeholders={
            "hook": failure.hook.replace("`", "'"),
            "error": format_error(GitError(failure.output)),
        },
        data={"entry_id": entry_id},
    )


def delete_commit_hook_issue(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the commit hook repair."""
    ir.async_delete_issue(hass, DOMAIN, commit_hook_failed_issue_id(entry_id))


def sync_commit_hook_issue(
    hass: HomeAssistant,
    entry_id: str,
    git_manager: GitManager,
) -> None:
    """Align the repair with the Git layer's last hook rejection.

    Called on every coordinator refresh, so every commit path (file watcher,
    services, buttons, backup commits before a pull, restore) is covered
    without wiring each error handler separately. No Git command is run here.
    """
    failure = git_manager.hook_failure
    issue_exists = (
        ir.async_get(hass).async_get_issue(
            DOMAIN, commit_hook_failed_issue_id(entry_id)
        )
        is not None
    )
    if failure is None:
        if issue_exists:
            delete_commit_hook_issue(hass, entry_id)
        return
    if not issue_exists:
        _LOGGER.error(
            "The Git hook '%s' rejected a commit, so changes stay uncommitted "
            "until it accepts them. A repair has been created under "
            "Settings > System > Repairs: %s",
            failure.hook,
            failure.output,
        )
    create_commit_hook_issue(hass, entry_id, failure)
