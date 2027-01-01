"""Offline regression tests; all RT Key HTTP and registry writes are mocked."""

import asyncio
from datetime import datetime, timezone
from io import BytesIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import jwt
from PIL import Image
import requests

from custom_components.rtkey import (
    CONF_CAMERA_IMAGE_REFRESH_INTERVAL,
    CONF_NAME,
    CONF_TOKEN,
    REQUEST_TIMEOUT,
    RTKeyAPIError,
    RTKeyCamerasApi,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.rtkey.camera import RTKeyCamera
from custom_components.rtkey.identity import migrate_legacy_entities
from custom_components.rtkey.image import RTKeyCameraImageEntity
from custom_components.rtkey.switch import RTKeySwitchEntity


class FakeHass:
    def __init__(self):
        # ImageEntity creates HA's shared HTTP client on current Core. The
        # mocked event bus is needed for its shutdown callback registration.
        self.data = {}
        self.bus = Mock()

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def entry(entry_id="entry"):
    return SimpleNamespace(
        entry_id=entry_id,
        data={CONF_NAME: "Flat1"},
        options={CONF_TOKEN: "private-token", CONF_CAMERA_IMAGE_REFRESH_INTERVAL: 2},
    )


def response(status=200, body=b"", content_type="application/json"):
    result = requests.Response()
    result.status_code = status
    result._content = body
    result.headers["Content-Type"] = content_type
    return result


def json_response(data, status=200):
    return response(status, json.dumps(data).encode())


def jpeg_bytes():
    buf = BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, "JPEG")
    return buf.getvalue()


class APITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = RTKeyCamerasApi(FakeHass(), entry())

    async def test_open_success_uses_one_bounded_post_without_redirect(self):
        with patch("requests.post", return_value=response(204)) as post:
            await self.api.open_intercom("gate-id")
        self.assertEqual(post.call_count, 1)
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(post.call_args.kwargs["timeout"], REQUEST_TIMEOUT)

    async def test_open_failure_does_not_retry_or_expose_token(self):
        for result in (
            response(302),
            response(401),
            response(503),
            json_response({"success": False}),
            json_response({"data": {"success": False}}),
            json_response({"status": "failed"}),
            json_response({"code": 403}),
            json_response("error"),
            json_response([{"success": False}]),
            response(body=b"<html>not an API response</html>"),
        ):
            with self.subTest(status=result.status_code, body=result.content):
                with patch("requests.post", return_value=result) as post:
                    with self.assertRaises(RTKeyAPIError):
                        await self.api.open_intercom("gate-id")
                self.assertEqual(post.call_count, 1)

        with patch("requests.post", side_effect=requests.exceptions.Timeout(
            "private-token signed-url"
        )) as post:
            with self.assertRaisesRegex(RTKeyAPIError, "^RT Key POST request failed$") as exc:
                await self.api.open_intercom("gate-id")
        self.assertIsNone(exc.exception.__cause__)
        self.assertTrue(exc.exception.__suppress_context__)
        self.assertEqual(post.call_count, 1)

    async def test_snapshot_rejects_error_and_corrupt_bytes_then_caches_valid_jpeg(self):
        token = {
            "screenshot_url_template": "https://example.invalid/{size}/{timestamp}/{cdn_token}",
            "screenshot_token": "private-token",
            "user_token": "private-user-token",
        }
        good = jpeg_bytes()
        with patch.object(self.api, "_camera_with_token", AsyncMock(return_value=token)):
            for bad in (
                response(503),
                response(body=b'{"error":"unavailable"}'),
                response(body=b"<html>error</html>", content_type="image/jpeg"),
            ):
                with patch("requests.get", return_value=bad):
                    self.assertIsNone(await self.api.get_camera_image("camera-id"))
                    self.assertNotIn("camera-id", self.api.cached_camera_images)
            with patch("requests.get", return_value=response(
                body=good, content_type="image/jpeg"
            )) as get:
                first, second = await asyncio.gather(
                    self.api.get_camera_image("camera-id"),
                    self.api.get_camera_image("camera-id"),
                )
            self.assertEqual(first, good)
            self.assertEqual(second, good)
            self.assertEqual(get.call_count, 1)
            self.assertEqual(get.call_args.kwargs["timeout"], REQUEST_TIMEOUT)
            self.assertIn("/large/", get.call_args.args[0])

    async def test_cached_image_expiration_does_not_remove_new_cache_or_leak_after_unload(self):
        token = {
            "screenshot_url_template": "https://example.invalid/{size}/{timestamp}/{cdn_token}",
            "screenshot_token": "private-token", "user_token": "private-user-token",
        }
        good = jpeg_bytes()
        with (
            patch.object(self.api, "_camera_with_token", AsyncMock(return_value=token)),
            patch("requests.get", return_value=response(body=good, content_type="image/jpeg")),
        ):
            await self.api.get_camera_image("cid")
        cached = self.api.cached_camera_images["cid"]
        timer = self.api.camera_image_expirations["cid"]
        self.api._expire_camera_image("cid", (0, b"old"))
        self.assertIs(self.api.cached_camera_images["cid"], cached)
        self.api.close()
        self.assertTrue(timer.cancelled())
        self.assertFalse(self.api.cached_camera_images)
        self.assertFalse(self.api.camera_image_expirations)

    async def test_invalid_inventory_is_not_cached_and_duplicate_remote_ids_are_deduplicated(self):
        with patch("requests.get", return_value=json_response({"success": False})):
            with self.assertRaises(RTKeyAPIError):
                await self.api.get_cameras_info()
        self.assertIsNone(self.api.cached_cameras_info)
        with patch("requests.get") as get:
            with self.assertRaises(RTKeyAPIError):
                await self.api.get_cameras_info()
            get.assert_not_called()
        jwt_token = jwt.encode({"exp": 4102444800}, "test-only-key-not-a-real-credential-1234", algorithm="HS256")
        camera = {"id": "id-1", "title": "same name",
                  "screenshot_token": jwt_token, "streamer_token": jwt_token}
        payload = {"data": {"items": [camera, dict(camera), dict(camera, id="id-2")]}}
        self.api.camera_inventory_failed_at = None  # simulate elapsed backoff
        with patch("requests.get", return_value=json_response(payload)) as get:
            result = await self.api.get_cameras_info()
            self.assertEqual(result, await self.api.get_cameras_info())
        self.assertEqual(get.call_count, 1)
        self.assertEqual([x["id"] for x in result["data"]["items"]], ["id-1", "id-2"])


class FakeEntityRegistry:
    def __init__(self, rows):
        self.rows = rows
        self.updated = []

    def async_get_entity_id(self, platform, integration, unique_id):
        return next((row.entity_id for row in self.rows
                     if row.domain == platform and row.platform == integration
                     and row.unique_id == unique_id), None)

    def async_update_entity(self, entity_id, *, new_unique_id):
        row = next(row for row in self.rows if row.entity_id == entity_id)
        row.unique_id = new_unique_id
        self.updated.append(entity_id)


def old_row(domain, name, device_id, entity_id=None, unique_id=None, entry_id="entry"):
    return SimpleNamespace(
        domain=domain, platform="rtkey", config_entry_id=entry_id, device_id=device_id,
        entity_id=entity_id or f"{domain}.{name}",
        unique_id=unique_id or f"{domain}-{domain}.{name}",
    )


def migrate(config_entry, platform, entities, rows, devices):
    registry = FakeEntityRegistry(rows)
    device_registry = SimpleNamespace(async_get=lambda key: devices.get(key))
    with (
        patch("custom_components.rtkey.identity.er.async_get", return_value=registry),
        patch("custom_components.rtkey.identity.dr.async_get", return_value=device_registry),
        patch("custom_components.rtkey.identity.er.async_entries_for_config_entry",
              side_effect=lambda registry, entry_id: [
                  row for row in registry.rows if row.config_entry_id == entry_id
              ]),
    ):
        migrate_legacy_entities(FakeHass(), config_entry, platform, entities)
        migrate_legacy_entities(FakeHass(), config_entry, platform, entities)
    return registry.updated


def device(identifier):
    return SimpleNamespace(identifiers={("rtkey", f"entry_{identifier}")})


class EntityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = FakeHass()
        self.entry = entry()
        self.api = RTKeyCamerasApi(self.hass, self.entry)
        # Entity ID construction is independent of the actual transliteration
        # library and of the cloud API.
        self.api.build_device_name = str

    def cameras(self, *specs):
        return [RTKeyCamera(self.hass, self.entry, self.api, {"id": cid, "title": title})
                for cid, title in specs]

    def control(self, identifier, camera_id, title):
        return RTKeySwitchEntity(
            self.hass, self.entry, self.api,
            {"id": identifier, "camera_id": camera_id, "name_by_company": title},
            {"title": title} if camera_id else None,
        )

    async def test_same_camera_name_never_moves_legacy_row_to_wrong_device(self):
        first, second = self.cameras(("id-1", "Shared"), ("id-2", "Shared"))
        row = old_row("camera", "shared", "dev2", entity_id="camera.user_renamed")
        self.assertNotEqual(first.unique_id, second.unique_id)
        updated = migrate(self.entry, "camera", [first, second], [row],
                          {"dev1": device("id-1"), "dev2": device("id-2")})
        self.assertEqual(updated, ["camera.user_renamed"])
        self.assertEqual(row.unique_id, second.unique_id)

    async def test_camera_and_image_renamed_preserve_registered_entity_ids(self):
        for platform, cls in (("camera", RTKeyCamera), ("image", RTKeyCameraImageEntity)):
            entity = cls(self.hass, self.entry, self.api, {
                "id": "id-1", "title": "New title",
            })
            row = old_row(platform, "old_title", "dev1", entity_id=f"{platform}.custom")
            updated = migrate(self.entry, platform, [entity], [row],
                              {"dev1": device("id-1")})
            self.assertEqual(updated, [f"{platform}.custom"])
            self.assertEqual(row.unique_id, f"entry:{platform}:id-1")

    async def test_active_switch_row_wins_over_stale_alias_without_changing_entity_id(self):
        switch = self.control("actuator", "camera-id", "Current")
        stale = old_row("switch", "old_name", "dev", entity_id="switch.stale")
        active = old_row("switch", "current", "dev", entity_id="switch.active")
        updated = migrate(self.entry, "switch", [switch], [stale, active],
                          {"dev": device("camera-id")})
        self.assertEqual(updated, ["switch.active"])
        self.assertEqual(active.unique_id, switch.unique_id)
        self.assertEqual(stale.unique_id, "switch-switch.old_name")

    async def test_shared_camera_controls_and_name_only_matches_are_not_reassigned(self):
        one = self.control("one", "camera-id", "Shared")
        two = self.control("two", "camera-id", "Shared")
        row = old_row("switch", "shared", "dev")
        self.assertEqual(migrate(self.entry, "switch", [one, two], [row],
                                 {"dev": device("camera-id")}), [])
        self.assertEqual(migrate(self.entry, "switch", [one], [row],
                                 {"dev": device("other-camera")}), [])
        self.assertEqual(migrate(self.entry, "switch", [one], [
            old_row("switch", "renamed", "dev")
        ], {"dev": device("camera-id")}), [])
        self.assertEqual(row.unique_id, "switch-switch.shared")

    async def test_existing_stable_row_wins_and_other_config_entry_not_touched(self):
        camera = self.cameras(("cid", "Current"))[0]
        old = old_row("camera", "current", "dev")
        stable = old_row("camera", "stable", "dev", unique_id=camera.unique_id)
        other = old_row("camera", "other", "dev", entry_id="other-entry")
        updated = migrate(self.entry, "camera", [camera], [old, stable, other],
                          {"dev": device("cid")})
        self.assertEqual(updated, [])
        self.assertEqual(other.unique_id, "camera-camera.other")

    async def test_switch_does_not_claim_success_or_schedule_pulse_on_api_error(self):
        switch = self.control("gate", None, "Gate")
        self.api.open_intercom = AsyncMock(side_effect=RTKeyAPIError("failed"))
        with (
            patch.object(RTKeySwitchEntity, "async_write_ha_state") as write,
            patch("custom_components.rtkey.switch.async_call_later") as later,
        ):
            with self.assertRaises(RTKeyAPIError):
                await switch.async_turn_on()
            self.assertFalse(switch.is_on)
            write.assert_not_called()
            later.assert_not_called()

    async def test_switch_accepted_pulse_is_cancelled_and_only_latest_timer_wins(self):
        switch = self.control("gate", None, "Gate")
        self.api.open_intercom = AsyncMock()
        cancel_first, cancel_second = Mock(), Mock()
        with (
            patch.object(RTKeySwitchEntity, "async_write_ha_state"),
            patch("custom_components.rtkey.switch.async_call_later",
                  side_effect=[cancel_first, cancel_second]),
        ):
            await switch.async_turn_on()
            self.assertTrue(switch.is_on)
            await switch.async_turn_on()
            cancel_first.assert_called_once()
            self.assertTrue(switch.is_on)
            await switch.async_turn_off()
            cancel_second.assert_called_once()
            self.assertFalse(switch.is_on)


class IntegrationSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_config_entry_forwards_all_platforms_from_mock_api_and_unloads(self):
        from custom_components.rtkey import camera, image, switch

        hass = FakeHass()
        hass.data = {}
        config_entry = entry()
        discovered = {}

        async def forward(config_entry, platforms):
            modules = {"camera": camera, "image": image, "switch": switch}
            for platform in platforms:
                name = str(platform.value)
                # The independent metering platform is exercised in
                # test_water.py, including first-refresh API failure.
                if name == "sensor":
                    continue
                await modules[name].async_setup_entry(
                    hass, config_entry, lambda entities, name=name: discovered.update(
                        {name: entities}
                    ),
                )

        hass.config_entries = SimpleNamespace(
            async_forward_entry_setups=AsyncMock(side_effect=forward),
            async_unload_platforms=AsyncMock(return_value=True),
        )
        valid_token = jwt.encode({"exp": 4102444800},
                                "test-only-key-not-a-real-credential-1234", algorithm="HS256")

        def get(url, **kwargs):
            if "/cameras?" in url:
                return json_response({"data": {"items": [
                    {"id": "camera-id", "title": "Door", "screenshot_token": valid_token,
                     "streamer_token": valid_token}
                ]}})
            return json_response({"data": {"devices": [
                {"id": "intercom-id", "camera_id": "camera-id", "name_by_company": "Door"}
            ] if url.endswith("/intercom") else [
                {"id": "barrier-id", "name_by_company": "Barrier"}
            ]}})

        fake_registry = FakeEntityRegistry([])
        with (
            patch("requests.get", side_effect=get) as request,
            patch("requests.post") as post,
            patch("custom_components.rtkey.identity.er.async_get", return_value=fake_registry),
            patch("custom_components.rtkey.identity.er.async_entries_for_config_entry",
                  return_value=[]),
            patch("custom_components.rtkey.identity.dr.async_get"),
        ):
            self.assertTrue(await async_setup_entry(hass, config_entry))
            self.assertEqual(len(discovered["camera"]), 1)
            self.assertEqual(len(discovered["image"]), 1)
            self.assertEqual(len(discovered["switch"]), 2)
            self.assertEqual({e.unique_id for group in discovered.values() for e in group},
                             {"entry:camera:camera-id", "entry:image:camera-id",
                              "entry:switch:intercom-id", "entry:switch:barrier-id"})
            self.assertEqual(request.call_count, 3)
            post.assert_not_called()
            self.assertTrue(await async_unload_entry(hass, config_entry))
            self.assertNotIn(config_entry.entry_id, hass.data)
