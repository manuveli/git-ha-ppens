"""Constants for the git-ha-ppens integration."""

from __future__ import annotations

import ipaddress
import re
from typing import Final
from urllib.parse import urlsplit

DOMAIN: Final = "git_ha_ppens"
PLATFORMS: Final = ["sensor", "binary_sensor", "button"]

# Configuration keys
CONF_REPO_PATH: Final = "repo_path"
CONF_GIT_USER: Final = "git_user"
CONF_GIT_EMAIL: Final = "git_email"
CONF_AUTO_COMMIT: Final = "auto_commit"
CONF_AUTO_PUSH: Final = "auto_push"
CONF_AUTO_PULL: Final = "auto_pull"
CONF_COMMIT_INTERVAL: Final = "commit_interval"
CONF_REMOTE_URL: Final = "remote_url"
CONF_AUTH_METHOD: Final = "auth_method"
CONF_AUTH_TOKEN: Final = "auth_token"
CONF_AUTH_USERNAME: Final = "auth_username"
CONF_SSH_KEY_PATH: Final = "ssh_key_path"
CONF_SCAN_INTERVAL: Final = "scan_interval"
CONF_AI_COMMIT_MESSAGES: Final = "ai_commit_messages"
CONF_AI_AGENT_ID: Final = "ai_agent_id"
CONF_FETCH_INTERVAL: Final = "fetch_interval"
CONF_REMOTE_POLLING: Final = "remote_polling"
CONF_WEBHOOK_ID: Final = "webhook_id"
CONF_WEBHOOK_SECRET: Final = "webhook_secret"
CONF_AUTO_GC: Final = "auto_gc"
CONF_AUTO_GC_INTERVAL_DAYS: Final = "auto_gc_interval_days"
CONF_GITIGNORE_CONTENT: Final = "gitignore_content"
CONF_GITIGNORE_CUSTOM: Final = "gitignore_custom"
CONF_GITIGNORE_INITIALIZED: Final = "gitignore_initialized"
CONF_GITIGNORE_MIGRATION_VERSION: Final = "gitignore_migration_version"
CONF_PRE_DEPLOY_CHECK: Final = "pre_deploy_check"
CONF_PRE_DEPLOY_FAIL_OPEN: Final = "pre_deploy_fail_open"
CONF_RESTORE_TARGET: Final = "restore_target"
CONF_RESTORE_CONFIRM: Final = "restore_confirm"
CONF_RESTORE_PUSH: Final = "restore_push"
CONF_COMMIT_SIGNING: Final = "commit_signing"
CONF_SIGNING_KEY_PATH: Final = "signing_key_path"
CONF_SOPS_ENABLED: Final = "sops_enabled"
CONF_SOPS_AGE_KEY: Final = "sops_age_key"
CONF_SOPS_AGE_RECIPIENT: Final = "sops_age_recipient"
CONF_SOPS_BINARY_PATH: Final = "sops_binary_path"
CONF_SOPS_SECRETS_FILES: Final = "sops_secrets_files"

# Authentication methods
AUTH_NONE: Final = "none"
AUTH_TOKEN: Final = "token"
AUTH_SSH: Final = "ssh"

# Unencrypted http:// remotes are accepted only for hosts that are reachable
# solely inside a local or overlay network. Everything else must use HTTPS or
# SSH so that tokens and configuration contents never cross the internet in
# plain text.
LOCAL_HTTP_HOST_SUFFIXES: Final = (".local", ".lan", ".home.arpa", ".internal")
# Explicit list instead of ipaddress.is_private: its meaning differs between
# Python versions and it also covers non-local special-purpose ranges.
LOCAL_HTTP_NETWORKS: Final = tuple(
    ipaddress.ip_network(network)
    for network in (
        "10.0.0.0/8",  # RFC 1918 private
        "172.16.0.0/12",  # RFC 1918 private
        "192.168.0.0/16",  # RFC 1918 private
        "127.0.0.0/8",  # loopback
        "169.254.0.0/16",  # link-local
        "100.64.0.0/10",  # RFC 6598 shared (CGNAT, Tailscale)
        "::1/128",  # loopback
        "fc00::/7",  # unique local addresses
        "fe80::/10",  # link-local
    )
)

# Defaults
DEFAULT_COMMIT_INTERVAL: Final = 300  # seconds (5 minutes)
DEFAULT_SCAN_INTERVAL: Final = 30  # seconds
DEFAULT_FETCH_INTERVAL: Final = 300  # seconds (5 minutes)
DEFAULT_AUTO_GC: Final = False
DEFAULT_AUTO_GC_INTERVAL_DAYS: Final = 7  # days
AUTO_GC_INTERVAL_MIN_DAYS: Final = 1
AUTO_GC_INTERVAL_MAX_DAYS: Final = 30
# Commit signing is strictly opt-in: existing entries have no key and stay off.
DEFAULT_COMMIT_SIGNING: Final = False
# "gpg.format=ssh" was added in Git 2.34.
SSH_SIGNING_MIN_GIT_VERSION: Final = (2, 34)
DEFAULT_BRANCH: Final = "main"
DEFAULT_TOKEN_AUTH_USERNAME: Final = "oauth2"
DEFAULT_AI_DIFF_MAX_CHARS: Final = 8000
DEFAULT_AI_STATUS_MAX_CHARS: Final = 2000
DEFAULT_PRE_DEPLOY_CHECK: Final = False
# Leftover temporary Git files above this size raise a repair issue.
GC_GARBAGE_WARN_BYTES: Final = 1024**3  # 1 GiB
# How often repository size metrics are refreshed and auto-GC is considered.
REPOSITORY_MAINTENANCE_INTERVAL: Final = 600  # seconds (10 minutes)
RESTORE_HISTORY_LIMIT: Final = 20
RESTORE_PREVIEW_COMMIT_LIMIT: Final = 20
RESTORE_PREVIEW_FILE_LIMIT: Final = 50
GITIGNORE_MIGRATION_VERSION: Final = 1
# SopsManager matches these case-insensitively, so one entry per pattern also
# covers e.g. "GCP_CREDS.json".
DEFAULT_SOPS_SECRETS_FILES: Final = (
    "secrets.yaml",
    "**/secrets.yaml",
    "*gcp*.json",
    "*service_account*.json",
)
SOPS_ENC_EXTENSION: Final = ".enc.yaml"

# The sops release the options flow can download, pinned with the SHA-256
# from the release's sops-v3.13.3.checksums.txt and the asset size in bytes.
SOPS_DOWNLOAD_VERSION: Final = "v3.13.3"
SOPS_DOWNLOAD_URL: Final = (
    "https://github.com/getsops/sops/releases/download/"
    "{version}/sops-{version}.linux.{arch}"
)
SOPS_DOWNLOAD_ASSETS: Final = {
    "amd64": (
        "e5bec3346a873ae91d871550f3e698c1aad962aff462a080e40f25fde17fef6b",
        52121762,
    ),
    "arm64": (
        "53b0abacd38ef1b12a66d6c100956691b9cefce018d91f81e73ddf7438b94d77",
        48300194,
    ),
}
# File name of the downloaded copy in the integration's .storage folder
SOPS_DOWNLOAD_FILENAME: Final = "sops"

# Persistent runtime storage
STORAGE_VERSION: Final = 1
STORAGE_KEY_PREFIX: Final = f"{DOMAIN}.runtime_state"
STORAGE_LAST_FETCH_TIME: Final = "last_fetch_time"
STORAGE_LAST_PULL_TIME: Final = "last_pull_time"
STORAGE_LAST_PUSH_TIME: Final = "last_push_time"
STORAGE_LAST_GC_TIME: Final = "last_gc_time"

# Events
EVENT_COMMIT: Final = f"{DOMAIN}_commit"
EVENT_PUSH: Final = f"{DOMAIN}_push"
EVENT_PULL: Final = f"{DOMAIN}_pull"
EVENT_ERROR: Final = f"{DOMAIN}_error"
EVENT_FETCH: Final = f"{DOMAIN}_fetch"
EVENT_SECRET_DETECTED: Final = f"{DOMAIN}_secret_detected"
EVENT_CHECK_FAILED: Final = f"{DOMAIN}_check_failed"
EVENT_RESTORE: Final = f"{DOMAIN}_restore"
EVENT_GC: Final = f"{DOMAIN}_gc"
EVENT_SOPS_ENCRYPTED: Final = f"{DOMAIN}_sops_encrypted"
EVENT_SOPS_DECRYPTED: Final = f"{DOMAIN}_sops_decrypted"
EVENT_SOPS_ERROR: Final = f"{DOMAIN}_sops_error"

# Repairs
REPAIR_STALE_INDEX_LOCK: Final = "stale_index_lock"
REPAIR_UNSAFE_REPOSITORY_LAYOUT: Final = "unsafe_repository_layout"
REPAIR_REMOTE_AUTHENTICATION: Final = "remote_authentication_failed"
REPAIR_REMOTE_AUTHENTICATION_TOKEN: Final = "remote_authentication_failed_token"
REPAIR_PUSH_REJECTED: Final = "push_rejected"
REPAIR_LARGE_GIT_GARBAGE: Final = "large_git_garbage"
REPAIR_COMMIT_SIGNING_FAILED: Final = "commit_signing_failed"
REPAIR_COMMIT_HOOK_FAILED: Final = "commit_hook_failed"
REPAIR_TRACKED_PLAINTEXT_SECRET: Final = "tracked_plaintext_secret"
REPAIR_SOPS_FAILED: Final = "sops_failed"

# Reasons why a remote rejected a push. Each reason has its own repair
# translation: f"{REPAIR_PUSH_REJECTED}_{reason}".
PUSH_REJECTED_EMAIL_PRIVACY: Final = "email_privacy"
PUSH_REJECTED_PROTECTED_BRANCH: Final = "protected_branch"
PUSH_REJECTED_FILE_TOO_LARGE: Final = "file_too_large"
PUSH_REJECTED_NON_FAST_FORWARD: Final = "non_fast_forward"
PUSH_REJECTED_OTHER: Final = "other"


def stale_index_lock_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for an unrecoverable index lock."""
    return f"{REPAIR_STALE_INDEX_LOCK}_{entry_id}"


def unsafe_repository_layout_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for an unsafe repository layout."""
    return f"{REPAIR_UNSAFE_REPOSITORY_LAYOUT}_{entry_id}"


def remote_authentication_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for rejected remote credentials."""
    return f"{REPAIR_REMOTE_AUTHENTICATION}_{entry_id}"


def push_rejected_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for a push rejected by the remote."""
    return f"{REPAIR_PUSH_REJECTED}_{entry_id}"


def large_git_garbage_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for large leftover Git data."""
    return f"{REPAIR_LARGE_GIT_GARBAGE}_{entry_id}"


def commit_signing_failed_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for a failed commit signature."""
    return f"{REPAIR_COMMIT_SIGNING_FAILED}_{entry_id}"


def commit_hook_failed_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for a commit rejected by a Git hook."""
    return f"{REPAIR_COMMIT_HOOK_FAILED}_{entry_id}"


def tracked_plaintext_secret_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for a tracked plaintext secret."""
    return f"{REPAIR_TRACKED_PLAINTEXT_SECRET}_{entry_id}"


def sops_failed_issue_id(entry_id: str) -> str:
    """Return the entry-specific issue ID for secrets SOPS could not sync."""
    return f"{REPAIR_SOPS_FAILED}_{entry_id}"


def is_local_network_host(host: str) -> bool:
    """Return whether a remote host is only reachable inside a local network.

    Accepted are private, loopback, link-local and shared (CGNAT/Tailscale)
    IP addresses, ``localhost``, single-label names such as Docker service
    names, and names under suffixes reserved or conventionally used for local
    networks. This is a guard against accidentally sending credentials over
    the internet in plain text, not a network reachability check.
    """
    host = host.strip().rstrip(".").casefold()
    if not host:
        return False

    try:
        # Drop an IPv6 zone index such as "fe80::1%eth0" before parsing.
        address = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        address = None

    if address is not None:
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
            address = address.ipv4_mapped
        return any(
            address.version == network.version and address in network
            for network in LOCAL_HTTP_NETWORKS
        )

    if "." not in host:
        # Git resolves purely numeric single labels as IPv4 addresses
        # ("134744072" is 8.8.8.8), so they cannot count as local names.
        return host == "localhost" or not re.fullmatch(
            r"0x[0-9a-f]+|[0-9]+", host
        )

    return host.endswith(LOCAL_HTTP_HOST_SUFFIXES)


def is_local_http_remote_url(url: str) -> bool:
    """Return whether a URL is an http:// remote on a local network host."""
    try:
        parsed = urlsplit(url.strip())
        host = parsed.hostname
    except ValueError:
        return False

    return (
        parsed.scheme.lower() == "http"
        and host is not None
        and is_local_network_host(host)
    )


# Sensor keys
SENSOR_LAST_COMMIT: Final = "last_commit"
SENSOR_LAST_COMMIT_TIME: Final = "last_commit_time"
SENSOR_UNCOMMITTED_CHANGES: Final = "uncommitted_changes"
SENSOR_BRANCH: Final = "branch"
SENSOR_REMOTE_STATUS: Final = "remote_status"
SENSOR_REPO_SIZE: Final = "repo_size"
SENSOR_GARBAGE_SIZE: Final = "garbage_size"
SENSOR_SOPS_STATUS: Final = "sops_status"

# Binary sensor keys
BINARY_SENSOR_DIRTY: Final = "dirty"
BINARY_SENSOR_SOPS_READY: Final = "sops_ready"

# States of the SOPS status sensor
SOPS_STATUS_READY: Final = "ready"
SOPS_STATUS_SOPS_NOT_FOUND: Final = "sops_not_found"
SOPS_STATUS_KEY_MISSING: Final = "key_missing"

# Service names
SERVICE_COMMIT: Final = "commit"
SERVICE_PUSH: Final = "push"
SERVICE_PULL: Final = "pull"
SERVICE_SYNC: Final = "sync"
SERVICE_FETCH: Final = "fetch"
SERVICE_DIFF: Final = "diff"
SERVICE_DISCARD_CHANGES: Final = "discard_changes"
SERVICE_GC: Final = "gc"
SERVICE_ENCRYPT_SECRETS: Final = "encrypt_secrets"
SERVICE_DECRYPT_SECRETS: Final = "decrypt_secrets"

# Service parameters
ATTR_MESSAGE: Final = "message"
ATTR_FILES: Final = "files"

# Base entity IDs. Entry-specific helpers below keep technical IDs independent
# from areas, device names, and localized entity display names.
SENSOR_ENTITY_IDS: Final = {
    "last_commit": f"sensor.{DOMAIN}_last_commit",
    "last_commit_time": f"sensor.{DOMAIN}_last_commit_time",
    "uncommitted_changes": f"sensor.{DOMAIN}_uncommitted_changes",
    "branch": f"sensor.{DOMAIN}_branch",
    "remote_status": f"sensor.{DOMAIN}_remote_status",
    "last_fetch_time": f"sensor.{DOMAIN}_last_fetch_time",
    "last_pull_time": f"sensor.{DOMAIN}_last_pull_time",
    "last_push_time": f"sensor.{DOMAIN}_last_push_time",
    "commits_behind": f"sensor.{DOMAIN}_commits_behind",
    "commits_ahead": f"sensor.{DOMAIN}_commits_ahead",
    SENSOR_REPO_SIZE: f"sensor.{DOMAIN}_{SENSOR_REPO_SIZE}",
    SENSOR_GARBAGE_SIZE: f"sensor.{DOMAIN}_{SENSOR_GARBAGE_SIZE}",
}
BINARY_SENSOR_ENTITY_IDS: Final = {
    "dirty": f"binary_sensor.{DOMAIN}_dirty",
}
BUTTON_ENTITY_IDS: Final = {
    "push": f"button.{DOMAIN}_push",
    "pull": f"button.{DOMAIN}_pull",
    "fetch": f"button.{DOMAIN}_fetch",
    "discard_changes": f"button.{DOMAIN}_discard_changes",
}

ENTITY_ID_KEYS: Final = {
    "sensor": tuple(SENSOR_ENTITY_IDS),
    "binary_sensor": tuple(BINARY_SENSOR_ENTITY_IDS),
    "button": tuple(BUTTON_ENTITY_IDS),
}
# Only entries with SOPS enabled have these entities.
SOPS_ENTITY_ID_KEYS: Final = {
    "sensor": (SENSOR_SOPS_STATUS,),
    "binary_sensor": (BINARY_SENSOR_SOPS_READY,),
}


def _slugify(value: str) -> str:
    """Return a stable Home Assistant object-id safe slug."""
    slug = re.sub(r"[^a-z0-9_]+", "_", value.casefold())
    slug = re.sub(r"_+", "_", slug).strip("_")
    return slug or "repo"


def repo_path_slug(repo_path: str) -> str:
    """Return a stable slug for the configured repository path."""
    parts = [part for part in repo_path.replace("\\", "/").split("/") if part]
    return _slugify(parts[-1] if parts else "repo")


def stable_entity_id(
    platform: str,
    key: str,
    repo_path: str,
    entry_id: str,
    *,
    include_repo_slug: bool,
    include_entry_id: bool = False,
) -> str:
    """Return the desired stable entity ID for an entry entity."""
    object_id_parts = [DOMAIN]
    if include_repo_slug:
        object_id_parts.append(repo_path_slug(repo_path))
    if include_entry_id:
        object_id_parts.append(_slugify(entry_id[:8]))
    object_id_parts.append(key)
    return f"{platform}.{'_'.join(object_id_parts)}"


def stable_entity_id_targets(
    entry_id: str,
    repo_path: str,
    platform: str,
    keys: tuple[str, ...],
    *,
    include_repo_slug: bool,
    include_entry_id: bool = False,
) -> dict[str, str]:
    """Return stable entity ID targets for one platform of a config entry."""
    return {
        key: stable_entity_id(
            platform,
            key,
            repo_path,
            entry_id,
            include_repo_slug=include_repo_slug,
            include_entry_id=include_entry_id,
        )
        for key in keys
    }


def button_entity_id_targets(
    entry_id: str,
    repo_path: str,
    *,
    include_repo_slug: bool,
    include_entry_id: bool = False,
) -> dict[str, str]:
    """Return known button unique IDs and their stable entity IDs."""
    return {
        f"{entry_id}_{key}": entity_id
        for key, entity_id in stable_entity_id_targets(
            entry_id,
            repo_path,
            "button",
            ENTITY_ID_KEYS["button"],
            include_repo_slug=include_repo_slug,
            include_entry_id=include_entry_id,
        ).items()
    }


# Default .gitignore entries for Home Assistant
DEFAULT_GITIGNORE_ENTRIES: Final = [
    "# git-ha-ppens: Auto-generated .gitignore for Home Assistant",
    "# Sensitive files",
    "secrets.yaml",
    ".storage/",
    ".cloud/",
    "tls/",
    ".ssh/",
    "",
    "# Database and logs",
    "*.db",
    "*.db-shm",
    "*.db-wal",
    "*.log",
    "home-assistant_v2.db",
    "home-assistant.log*",
    "zigbee.db",
    "OZW_Log.txt",
    "",
    "# System files",
    ".HA_VERSION",
    "known_devices.yaml",
    "",
    "# Python cache",
    "__pycache__/",
    "*.pyc",
    "*.pyo",
    "",
    "# Other",
    ".git/",
    "deps/",
    "tts/",
    ".venv/",
    "custom_components/",
    "www/snapshots/",
    "",
    "# ESPHome Device Builder runtime",
    "esphome/.esphome/",
    "esphome/.device-builder.json",
    "esphome/.device-builder-peer-link-key.bin",
    "esphome/.receiver_peers.json",
    "esphome/.offloader_pairings.json",
    "",
    "# Zigbee2MQTT",
    "zigbee2mqtt/state.json",
    "zigbee2mqtt/coordinator_backup.json",
    "",
    "# Sensitive/runtime files",
    ".jwt_secret",
    "SERVICE_ACCOUNT.json",
    ".cache/",
    ".claude/",
    "ip_bans.yaml",
    ".ha_run.lock",
    ".exports",
    ".timeline",
    ".vacuum",
    "",
    "# Editor swap files",
    "*.swp",
    "*.swo",
    "",
    "# Claude Code",
    "CLAUDE.md",
]

# Home Assistant Core/Container writes local backup archives below the config
# directory. Home Assistant OS/Supervised stores backups outside that directory,
# so these entries are added only after the installation type is checked.
CORE_BACKUP_GITIGNORE_PATTERNS: Final = (
    "backups/*.tar",
    "tmp_backups/*.tar",
)
CORE_BACKUP_GITIGNORE_ENTRIES: Final = (
    "",
    "# Home Assistant Core/Container backup archives",
    *CORE_BACKUP_GITIGNORE_PATTERNS,
)
CORE_BACKUP_GITIGNORE_PROBES: Final = {
    "backups/*.tar": "backups/.git-ha-ppens-ignore-probe.tar",
    "tmp_backups/*.tar": "tmp_backups/.git-ha-ppens-ignore-probe.tar",
}

# Secret detection patterns (regex)
SECRET_PATTERNS: Final = [
    r"(?i)(api[_-]?key|apikey)\s*[:=]\s*['\"]?[\w\-]{16,}",
    r"(?i)(password|passwd|pwd)\s*[:=]\s*['\"]?.+['\"]?",
    r"(?i)(secret|token|access[_-]?key)\s*[:=]\s*['\"]?[\w\-]{16,}",
    r"(?i)(private[_-]?key)\s*[:=]\s*['\"]?[\w\-/+=]+",
    r"ghp_[a-zA-Z0-9]{36}",  # GitHub personal access token
    r"gho_[a-zA-Z0-9]{36}",  # GitHub OAuth token
    r"glpat-[\w\-]{20}",  # GitLab personal access token
    r"sk-[a-zA-Z0-9]{32,}",  # OpenAI-style keys
]
