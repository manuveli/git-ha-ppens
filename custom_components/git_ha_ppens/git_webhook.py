"""Authenticated push notifications for a configured origin."""

from __future__ import annotations

import hashlib
import hmac
import json
from http import HTTPStatus
from typing import TYPE_CHECKING

from aiohttp.web import Request, Response
from homeassistant.components import webhook
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.network import NoURLAvailableError, get_url

from .const import CONF_WEBHOOK_ID, DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .coordinator import GitHaPpensCoordinator

MAX_WEBHOOK_BODY = 1024 * 1024


def webhook_path(identifier: str) -> str:
    """Return the endpoint path for this config entry."""
    return webhook.async_generate_path(f"{DOMAIN}_{identifier}")


def webhook_url(hass: HomeAssistant, identifier: str) -> str:
    """Prefer the public HTTPS address and fall back to a local test URL."""
    try:
        base_url = get_url(
            hass, allow_internal=False, allow_cloud=False, require_ssl=True
        )
    except NoURLAvailableError:
        try:
            base_url = get_url(hass, allow_cloud=False, require_current_request=True)
        except NoURLAvailableError:
            try:
                base_url = get_url(hass, allow_cloud=False)
            except NoURLAvailableError:
                return ""
    return base_url.rstrip("/") + webhook_path(identifier)


def is_valid_webhook_secret(secret: str) -> bool:
    """Require a printable ASCII secret of at least 32 characters."""
    return isinstance(secret, str) and len(secret) >= 32 and all(
        "!" <= char <= "~" for char in secret
    )


def _signature_matches(secret: str, body: bytes | bytearray, signature: str) -> bool:
    """Authenticate the exact bytes delivered by GitHub."""
    expected = hmac.new(secret.encode("ascii"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(f"sha256={expected}".encode(), signature.encode())


@callback
def async_register_git_webhook(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: GitHaPpensCoordinator,
    secret: str,
) -> None:
    """Register a POST-only endpoint for this entry's current branch."""
    identifier = entry.data.get(CONF_WEBHOOK_ID, entry.entry_id)
    webhook_id = f"{DOMAIN}_{identifier}"

    async def handle_push(
        _hass: HomeAssistant, _webhook_id: str, request: Request
    ) -> Response:
        signature = request.headers.get("X-Hub-Signature-256", "")
        if (
            len(signature) != 71
            or not signature.isascii()
            or not signature.startswith("sha256=")
        ):
            return Response(status=HTTPStatus.UNAUTHORIZED)

        if (
            request.content_length is not None
            and request.content_length > MAX_WEBHOOK_BODY
        ):
            return Response(status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        body = bytearray()
        async for chunk in request.content.iter_chunked(64 * 1024):
            body.extend(chunk)
            if len(body) > MAX_WEBHOOK_BODY:
                return Response(status=HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        if not _signature_matches(secret, body, signature):
            return Response(status=HTTPStatus.UNAUTHORIZED)
        if request.headers.get("X-GitHub-Event") != "push":
            return Response(status=HTTPStatus.NO_CONTENT)

        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return Response(status=HTTPStatus.BAD_REQUEST)
        if not isinstance(payload, dict) or not isinstance(payload.get("ref"), str):
            return Response(status=HTTPStatus.BAD_REQUEST)
        if payload.get("deleted") or not coordinator.async_queue_webhook_refresh(
            payload["ref"]
        ):
            return Response(status=HTTPStatus.NO_CONTENT)

        entry.async_create_background_task(
            hass, coordinator.async_request_refresh(), name=f"{webhook_id}_refresh"
        )
        return Response(status=HTTPStatus.ACCEPTED)

    webhook.async_register(
        hass,
        DOMAIN,
        "git-ha-ppens push notification",
        webhook_id,
        handle_push,
        local_only=False,
        allowed_methods=("POST",),
    )
    entry.async_on_unload(lambda: webhook.async_unregister(hass, webhook_id))
