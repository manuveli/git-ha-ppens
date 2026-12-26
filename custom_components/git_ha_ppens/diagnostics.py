"""Diagnostics support for git-ha-ppens."""

from __future__ import annotations

import dataclasses
import os
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_AUTH_TOKEN,
    CONF_AUTH_USERNAME,
    CONF_COMMIT_SIGNING,
    CONF_GIT_EMAIL,
    CONF_GIT_USER,
    CONF_REMOTE_URL,
    CONF_REPO_PATH,
    CONF_SIGNING_KEY_PATH,
    CONF_SOPS_AGE_KEY,
    CONF_SSH_KEY_PATH,
    CONF_SSH_KNOWN_HOSTS_PATH,
    DEFAULT_COMMIT_SIGNING,
    DOMAIN,
)
from .git_manager import GitError, GitManager
from .repository_migration import async_assess_esphome_repository_migration


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    git_manager: GitManager | None = entry_data.get("git_manager")
    if git_manager is None:
        git_manager = GitManager(
            entry.data[CONF_REPO_PATH],
            entry.data.get(CONF_GIT_USER, ""),
            entry.data.get(CONF_GIT_EMAIL, ""),
        )
    file_watcher = entry_data.get("file_watcher")

    diagnostics: dict[str, Any] = {
        "config_entry": _redact_config(dict(entry.data)),
    }

    if git_manager:
        # Git info
        repo_path = git_manager.repo_path
        try:
            repo_stat = os.stat(repo_path)
            repo_owner_uid = repo_stat.st_uid
            process_uid = os.getuid()
            uid_mismatch = repo_owner_uid != process_uid
        except OSError:
            repo_owner_uid = None
            process_uid = os.getuid()
            uid_mismatch = None

        try:
            unsafe_repository_paths = (
                await git_manager.get_unsafe_repository_paths()
            )
            repository_layout_safe: bool | None = not unsafe_repository_paths
        except GitError:
            unsafe_repository_paths = []
            repository_layout_safe = None

        migration_assessment = (
            await async_assess_esphome_repository_migration(
                git_manager,
                unsafe_repository_paths
                if repository_layout_safe is not None
                else None,
            )
        )

        diagnostics["git"] = {
            "version": await git_manager.get_git_version(),
            "repo_initialized": await git_manager.is_repo_initialized(),
            "repo_owner_uid": repo_owner_uid,
            "process_uid": process_uid,
            "uid_mismatch": uid_mismatch,
            "repository_layout_safe": repository_layout_safe,
            "repository_layout_unsafe_paths": unsafe_repository_paths,
            "repository_layout_migration_eligible": (
                migration_assessment.eligible
            ),
            "repository_layout_migration_reason": migration_assessment.reason,
        }

        diagnostics["commit_signing"] = {
            "enabled": entry.data.get(
                CONF_COMMIT_SIGNING, DEFAULT_COMMIT_SIGNING
            ),
            "failure": git_manager.signing_failure is not None,
        }

        # Current status
        try:
            status = await git_manager.get_status()
            diagnostics["status"] = {
                "branch": status.branch,
                "dirty": status.dirty,
                "changed_files_count": len(status.changed_files),
                "untracked_files_count": len(status.untracked_files),
                "staged_files_count": len(status.staged_files),
                "last_commit_hash": status.last_commit_hash_short,
                "last_commit_time": (
                    status.last_commit_time.isoformat()
                    if status.last_commit_time
                    else None
                ),
                "total_commits": status.total_commits,
                "remote_configured": status.remote_configured,
                "ahead": status.ahead,
                "behind": status.behind,
            }
        except Exception:  # noqa: BLE001
            diagnostics["status"] = {"error": "Failed to get status"}

        # Recent commits (last 5)
        try:
            commits = await git_manager.get_log(5)
            diagnostics["recent_commits"] = [
                {
                    "hash": c.hash_short,
                    "message": c.message,
                    "author": c.author,
                    "timestamp": c.timestamp.isoformat(),
                }
                for c in commits
            ]
        except Exception:  # noqa: BLE001
            diagnostics["recent_commits"] = []

        # Repository size and garbage collection state. Measured fresh with
        # read-only commands so diagnostics also work while the entry is not
        # loaded.
        coordinator = entry_data.get("coordinator")
        try:
            metrics = await git_manager.get_repository_metrics()
            diagnostics["repository_size"] = dataclasses.asdict(metrics)
        except Exception:  # noqa: BLE001
            diagnostics["repository_size"] = {"error": "Failed to measure"}
        if coordinator is not None:
            last_gc_time = coordinator.last_gc_time
            diagnostics["repository_size"]["auto_gc"] = (
                coordinator.auto_gc_enabled
            )
            diagnostics["repository_size"]["last_gc_time"] = (
                last_gc_time.isoformat() if last_gc_time else None
            )

    # File watcher status
    if file_watcher is not None:
        diagnostics["file_watcher"] = {
            "running": file_watcher.is_running,
        }

    return diagnostics


def _redact_config(config: dict[str, Any]) -> dict[str, Any]:
    """Redact sensitive values from configuration."""
    redacted = dict(config)

    # Redact token
    if redacted.get(CONF_AUTH_TOKEN):
        redacted[CONF_AUTH_TOKEN] = "**REDACTED**"

    # Authentication usernames can contain personal email addresses.
    if redacted.get(CONF_AUTH_USERNAME):
        redacted[CONF_AUTH_USERNAME] = "**REDACTED**"

    # Redact token from remote URL
    if redacted.get(CONF_REMOTE_URL):
        redacted[CONF_REMOTE_URL] = GitManager._redact_url(
            redacted[CONF_REMOTE_URL]
        )

    # Redact SSH key path partially
    if redacted.get(CONF_SSH_KEY_PATH):
        redacted[CONF_SSH_KEY_PATH] = "**REDACTED**"
    if redacted.get(CONF_SSH_KNOWN_HOSTS_PATH):
        redacted[CONF_SSH_KNOWN_HOSTS_PATH] = "**REDACTED**"
    if redacted.get(CONF_SIGNING_KEY_PATH):
        redacted[CONF_SIGNING_KEY_PATH] = "**REDACTED**"
    if redacted.get(CONF_SOPS_AGE_KEY):
        redacted[CONF_SOPS_AGE_KEY] = "**REDACTED**"

    return redacted
