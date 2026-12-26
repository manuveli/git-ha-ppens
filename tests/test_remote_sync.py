"""Regression coverage for signed pushes, polling and validation."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from http import HTTPStatus
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import voluptuous_serialize
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.check_config import async_check_ha_config_file

from custom_components.git_ha_ppens.checks import async_run_pre_deploy_check
from custom_components.git_ha_ppens.config_flow import (
    GitHaPpensConfigFlow,
    GitHaPpensOptionsFlow,
    _conversation_agent_selector,
)
from custom_components.git_ha_ppens.coordinator import GitHaPpensCoordinator
from custom_components.git_ha_ppens.diagnostics import _redact_config
from custom_components.git_ha_ppens.git_manager import (
    GitError,
    GitManager,
    GitStatus,
    PreDeployCheckError,
)
from custom_components.git_ha_ppens.git_webhook import (
    MAX_WEBHOOK_BODY,
    async_register_git_webhook,
    webhook_path,
)

SECRET = "example-test-only-0123456789-abcdefgh"
PUSH = b'{"ref":"refs/heads/main"}'
CHECKER = f"{async_check_ha_config_file.__module__}.async_check_ha_config_file"


class RemoteSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.hass = HomeAssistant(directory)
        self.manager = Mock()
        self.manager.repo_path = directory
        self.manager.sops_enabled = False
        self.manager.fetch = AsyncMock()
        self.manager.get_status = AsyncMock(return_value=GitStatus(branch="main"))
        self.manager.get_upstream_sha = AsyncMock(return_value="remote-head")
        self.manager.pull = AsyncMock(
            return_value=SimpleNamespace(commits_pulled=1, changed_files=[])
        )

    def coordinator(self, **kwargs):
        # Tests construct the coordinator outside Home Assistant's entry setup.
        with patch("homeassistant.helpers.frame.report_usage", create=True):
            coordinator = GitHaPpensCoordinator(
                self.hass, "test-entry", self.manager, remote_configured=True, **kwargs
            )
        coordinator.async_record_fetch_time = AsyncMock()
        coordinator.async_record_pull_time = AsyncMock()
        return coordinator

    async def test_polling_is_enabled_for_existing_entries(self):
        await self.coordinator()._async_update_data()
        self.manager.fetch.assert_awaited_once()

    async def test_disabled_polling_keeps_status_updates_local(self):
        self.manager.get_status.return_value = GitStatus(branch="main", ahead=1, behind=1)
        coordinator = self.coordinator(
            remote_polling=False, auto_pull=True, auto_push=True
        )
        status = await coordinator._async_update_data()
        self.assertEqual(status.behind, 1)
        self.manager.fetch.assert_not_awaited()
        self.manager.pull.assert_not_awaited()
        self.manager.push.assert_not_called()

    async def test_webhook_bypasses_interval_and_fetches_once(self):
        coordinator = self.coordinator(remote_polling=False)
        coordinator.data = await coordinator._async_update_data()
        self.assertFalse(coordinator.async_queue_webhook_refresh("refs/heads/other"))
        self.assertTrue(coordinator.async_queue_webhook_refresh("refs/heads/main"))
        self.assertFalse(coordinator.async_queue_webhook_refresh("refs/heads/main"))
        await coordinator._async_update_data()
        await coordinator._async_update_data()
        self.manager.fetch.assert_awaited_once()
        self.manager.pull.assert_not_awaited()

    async def test_webhook_reuses_validated_auto_pull(self):
        coordinator = self.coordinator(
            remote_polling=False, auto_pull=True, pre_deploy_check=True
        )
        self.manager.get_status.return_value = GitStatus(branch="main", behind=1)
        coordinator.data = await coordinator._async_update_data()
        coordinator.async_queue_webhook_refresh("refs/heads/main")
        with patch(
            "custom_components.git_ha_ppens.coordinator.async_ensure_repository_layout_safe",
            new_callable=AsyncMock,
        ):
            await coordinator._async_update_data()
        self.manager.pull.assert_awaited_once()
        validator = self.manager.pull.await_args.kwargs["validate"]
        with patch(CHECKER, side_effect=RuntimeError("test checker unavailable")):
            self.assertTrue(await validator())

    async def test_failed_webhook_fetch_does_not_apply_stale_tracking_state(self):
        coordinator = self.coordinator(remote_polling=False, auto_pull=True)
        self.manager.get_status.return_value = GitStatus(branch="main", behind=1)
        self.manager.fetch.side_effect = GitError("offline")
        coordinator.data = await coordinator._async_update_data()
        coordinator.async_queue_webhook_refresh("refs/heads/main")
        await coordinator._async_update_data()
        self.manager.fetch.assert_awaited_once()
        self.manager.pull.assert_not_awaited()

    async def test_checker_accepts_valid_configuration(self):
        with patch(CHECKER, return_value=SimpleNamespace(errors=[])):
            self.assertEqual(
                await async_run_pre_deploy_check(self.hass, self.manager.repo_path), []
            )

    async def test_checker_rejects_malformed_results(self):
        with patch(CHECKER, return_value=None):
            self.assertTrue(
                await async_run_pre_deploy_check(self.hass, self.manager.repo_path)
            )

    async def test_checker_fallback_applies_to_remote_merges_only(self):
        coordinator = self.coordinator(
            pre_deploy_check=True, pre_deploy_fail_open=True
        )
        with patch(CHECKER, side_effect=RuntimeError("test checker unavailable")):
            with self.assertLogs(
                "custom_components.git_ha_ppens.checks", level="WARNING"
            ) as logs:
                self.assertEqual(await coordinator.pre_deploy_validator()(), [])
            self.assertIn("checker fallback is enabled", logs.output[0])
            self.assertTrue(await coordinator.restore_validator()())

        invalid_result = SimpleNamespace(errors=[SimpleNamespace(message="Invalid YAML")])
        with patch(CHECKER, return_value=invalid_result):
            self.assertEqual(
                await coordinator.pre_deploy_validator()(), ["Invalid YAML"]
            )

    async def test_unavailable_checker_rolls_back_only_the_config_repository(self):
        def git(repo, *args):
            return subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Test",
                 "-c", "user.email=test@example.invalid", *args],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        def create_remote(root):
            git(root, "init", "-b", "main", "origin")
            origin = root / "origin"
            config = origin / "configuration.yaml"
            config.write_text("default_config:\n")
            git(origin, "add", "configuration.yaml")
            git(origin, "commit", "-m", "Working config")
            git(root, "clone", str(origin), "local")
            local = root / "local"
            original_head = git(local, "rev-parse", "HEAD")
            config.write_text("homeassistant:\n")
            git(origin, "commit", "-am", "Incoming config")
            return local, original_head

        local, original_head = await asyncio.to_thread(
            create_remote, Path(self.manager.repo_path)
        )
        self.manager = GitManager(str(local), "Test", "test@example.invalid")
        self.hass = HomeAssistant(str(local))
        coordinator = self.coordinator(pre_deploy_check=True)
        with patch(CHECKER, side_effect=RuntimeError("test checker unavailable")):
            with self.assertRaises(PreDeployCheckError):
                await self.manager.pull(validate=coordinator.pre_deploy_validator())

        self.assertEqual(await self.manager.get_head_sha(), original_head)
        self.assertEqual((local / "configuration.yaml").read_text(), "default_config:\n")
        self.assertEqual(await asyncio.to_thread(git, local, "status", "--porcelain"), "")


        # The same checkout can be managed as a separate repository. The HA
        # validator does not apply when it would be checking a different folder.
        self.hass = HomeAssistant(str(local.parent))
        coordinator = self.coordinator(pre_deploy_check=True)
        with patch(
            CHECKER, side_effect=RuntimeError("test checker unavailable")
        ) as checker, self.assertLogs(
            "custom_components.git_ha_ppens.checks", level="WARNING"
        ) as logs:
            result = await self.manager.pull(validate=coordinator.pre_deploy_validator())
        checker.assert_not_called()
        self.assertIn("Pre-deploy check skipped", logs.output[0])
        self.assertEqual(result.commits_pulled, 1)
        self.assertEqual((local / "configuration.yaml").read_text(), "homeassistant:\n")


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.hass = HomeAssistant(directory)
        self.entry = Mock(entry_id="test-entry", data={})
        self.entry.async_create_background_task.side_effect = (
            lambda hass, coro, *, name: coro.close()
        )
        self.coordinator = Mock()
        self.coordinator.async_request_refresh = AsyncMock()
        async_register_git_webhook(self.hass, self.entry, self.coordinator, SECRET)
        self.webhook_id = webhook_path(self.entry.entry_id).rsplit("/", 1)[-1]
        self.registration = self.hass.data["webhook"][self.webhook_id]

    async def deliver(self, body=PUSH, *, event="push", signature=None, signed=PUSH):
        if signature is None:
            signature = "sha256=" + hmac.new(
                SECRET.encode(), signed, hashlib.sha256
            ).hexdigest()

        async def chunks(size):
            for start in range(0, len(body), size):
                yield body[start:start + size]

        request = SimpleNamespace(
            headers={"X-Hub-Signature-256": signature, "X-GitHub-Event": event},
            content_length=None,
            content=SimpleNamespace(iter_chunked=chunks),
        )
        return await self.registration["handler"](self.hass, self.webhook_id, request)

    async def test_post_only_signed_push_schedules_refresh(self):
        self.assertEqual(self.registration["allowed_methods"], {"POST"})
        self.assertEqual((await self.deliver()).status, HTTPStatus.ACCEPTED)
        self.coordinator.async_queue_webhook_refresh.assert_called_once_with(
            "refs/heads/main"
        )
        self.entry.async_create_background_task.assert_called_once()
        unregister = self.entry.async_on_unload.call_args.args[0]
        unregister()
        self.assertNotIn(self.webhook_id, self.hass.data["webhook"])

    async def test_conversation_picker_has_guidance_when_service_is_missing(self):
        agent_id = "conversation.saved_agent"
        unavailable = _conversation_agent_selector(self.hass, agent_id)
        self.assertEqual(unavailable.selector_type, "constant")
        self.assertEqual(unavailable.config["value"], agent_id)
        self.assertIn("Set up", unavailable.config["label"])

        self.hass.services.async_register("conversation", "process", AsyncMock())
        available = _conversation_agent_selector(self.hass, agent_id)
        self.assertEqual(available.selector_type, "conversation_agent")

    async def test_setup_uses_the_same_webhook_url_as_options_and_registration(self):
        self.hass.config.external_url = "https://ha.example.invalid"
        flow = GitHaPpensConfigFlow()
        flow.hass = self.hass
        flow.flow_id = "setup-flow-id"
        flow._data["repo_path"] = "/test/config"
        flow.async_set_unique_id = AsyncMock()
        flow._abort_if_unique_id_configured = Mock()
        flow.async_create_entry = Mock(side_effect=lambda **entry: entry)

        initial = await flow.async_step_user()
        self.assertEqual(
            initial["data_schema"]({})["repo_path"], self.hass.config.config_dir
        )

        form = await flow.async_step_remote()
        with_error = await flow.async_step_remote({
            "github_webhook": {"webhook_secret": SECRET}
        })
        self.assertEqual(with_error["errors"]["base"], "webhook_requires_remote")
        expected_url = "https://ha.example.invalid/api/webhook/git_ha_ppens_setup-flow-id"
        values = form["data_schema"]({
            "remote_connection": {"remote_url": "https://git.example.invalid/ha.git"},
            "github_webhook": {"webhook_secret": SECRET},
            "polling": {"remote_polling": False, "fetch_interval": 180},
            "sync": {},
        })
        self.assertEqual(values["github_webhook"]["webhook_payload_url"], expected_url)
        created = await flow.async_step_remote(values)
        self.assertNotIn("webhook_payload_url", created["data"])
        self.assertNotIn("github_webhook", created["data"])
        self.assertNotIn("polling", created["data"])
        self.assertFalse(created["data"]["remote_polling"])
        self.assertEqual(created["data"]["fetch_interval"], 180)
        self.assertEqual(created["data"]["webhook_secret"], SECRET)
        self.assertEqual(created["data"]["remote_url"], "https://git.example.invalid/ha.git")

        entry = Mock(entry_id="different-entry-id", data=created["data"])
        options = GitHaPpensOptionsFlow(entry)
        options.hass = self.hass
        options.flow_id = "another-flow-id"
        general = await options.async_step_general()
        general_values = general["data_schema"]({
            "local_commits": {},
            "remote_connection": {},
            "github_webhook": {},
            "polling": {},
            "sync": {},
            "maintenance": {},
        })
        self.assertEqual(
            general_values["github_webhook"]["webhook_payload_url"], expected_url,
        )
        self.assertEqual(general_values["remote_connection"]["remote_url"],
                         "https://git.example.invalid/ha.git")
        self.assertEqual(
            general_values["polling"],
            {"remote_polling": False, "fetch_interval": 180},
        )
        self.assertEqual(general_values["local_commits"]["scan_interval"], 30)
        self.assertNotIn("scan_interval", general_values["maintenance"])
        for shown_form in (form, general):
            sections = voluptuous_serialize.convert(
                shown_form["data_schema"], custom_serializer=cv.custom_serializer
            )
            for field in sections:
                self.assertEqual(field["type"], "expandable")
                # An outer default would mask all child defaults in the frontend.
                self.assertNotIn("default", field)

        async_register_git_webhook(self.hass, entry, self.coordinator, SECRET)
        self.assertIn("git_ha_ppens_setup-flow-id", self.hass.data["webhook"])

    async def test_untrusted_or_unusable_deliveries_do_not_schedule_refresh(self):
        for body, options, expected in (
            (PUSH, {"signature": ""}, HTTPStatus.UNAUTHORIZED),
            (PUSH + b" ", {}, HTTPStatus.UNAUTHORIZED),
            (PUSH, {"event": "ping"}, HTTPStatus.NO_CONTENT),
            (b"{", {"signed": b"{"}, HTTPStatus.BAD_REQUEST),
            (b"x" * (MAX_WEBHOOK_BODY + 1), {}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
        ):
            with self.subTest(expected=expected):
                self.assertEqual((await self.deliver(body, **options)).status, expected)
        self.coordinator.async_queue_webhook_refresh.assert_not_called()
        self.entry.async_create_background_task.assert_not_called()

    async def test_diagnostics_redact_webhook_secret(self):
        config = {"webhook_secret": SECRET}
        self.assertEqual(_redact_config(config)["webhook_secret"], "**REDACTED**")
        self.assertEqual(config["webhook_secret"], SECRET)
