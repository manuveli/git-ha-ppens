"""Pre-deploy validation checks for git-ha-ppens.

Runs a Home Assistant configuration check against the on-disk config before
remote changes are kept. Used as a GitOps-style pre-deploy gate: if the check
fails, the caller rolls back to the last working state.
"""

from __future__ import annotations

import logging
import os

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_NOTIFICATION_ID = f"{DOMAIN}_pre_deploy_check_failed"


async def async_run_pre_deploy_check(
    hass: HomeAssistant,
    repo_path: str,
    *,
    fail_open: bool = False,
) -> list[str]:
    """Run the Home Assistant config check.

    Args:
        hass: The Home Assistant instance.
        repo_path: The repository path being managed.
        fail_open: Allow remote changes when the checker cannot run.

    Returns:
        A list of error messages. An empty list means the configuration is
        valid or the repository is outside the Home Assistant configuration
        directory. An unavailable checker is a validation failure unless
        fail_open is enabled.
    """
    # The HA config check validates hass.config.config_dir. It only makes sense
    # for the Home Assistant configuration directory.
    try:
        paths_match = await hass.async_add_executor_job(
            _same_directory, repo_path, hass.config.config_dir
        )
        if not paths_match:
            _LOGGER.warning(
                "Pre-deploy check skipped: repository path %s is not the Home "
                "Assistant config directory %s",
                repo_path,
                hass.config.config_dir,
            )
            return []

        # Imported lazily so the integration loads even on HA cores where the
        # helper signature differs.
        from homeassistant.helpers.check_config import async_check_ha_config_file

        result = await async_check_ha_config_file(hass)
        errors = [err.message for err in result.errors]
    except Exception as err:  # noqa: BLE001 - normalize checker failures
        if fail_open:
            _LOGGER.warning(
                "Home Assistant configuration check could not run (%s). "
                "Proceeding because the checker fallback is enabled.",
                type(err).__name__,
            )
            return []
        _LOGGER.error(
            "Home Assistant configuration check could not run (%s)",
            type(err).__name__,
        )
        return ["Home Assistant configuration check could not run."]
    if errors:
        _LOGGER.warning(
            "Pre-deploy check found %d configuration error(s)", len(errors)
        )
    return errors


def _same_directory(first: str, second: str) -> bool:
    return os.path.realpath(first) == os.path.realpath(second)


def notify_check_failed(hass: HomeAssistant, errors: list[str]) -> None:
    """Surface blocked remote changes in the UI via a notification."""
    bullet_list = "\n".join(f"- {err}" for err in errors) or "- (no details)"
    persistent_notification.async_create(
        hass,
        (
            "Remote repository changes were **blocked** because the Home "
            "Assistant configuration check failed. The repository was rolled "
            "back to the last working state.\n\n"
            f"Errors:\n{bullet_list}"
        ),
        title="git-ha-ppens: Remote changes blocked",
        notification_id=_NOTIFICATION_ID,
    )
