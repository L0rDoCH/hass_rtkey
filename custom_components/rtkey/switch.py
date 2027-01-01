import asyncio
from datetime import datetime
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later

from . import DOMAIN, RTKeyCamerasApi
from .identity import legacy_entity_id, migrate_legacy_entities, stable_unique_id


async def async_setup_entry(hass, config_entry, async_add_entities):
    cameras_api = hass.data[config_entry.entry_id]["cameras_api"]
    intercoms_info = await cameras_api.get_intercoms_info()
    barriers_info = await cameras_api.get_barriers_info()
    entities = []
    seen = set()
    for device_info in (
        *intercoms_info["data"]["devices"], *barriers_info["data"]["devices"]
    ):
        remote_id = str(device_info["id"])
        # Both endpoints may report the same actuator. Its /open URL is the same.
        if remote_id in seen:
            continue
        seen.add(remote_id)
        camera_id = device_info.get("camera_id")
        camera_info = await cameras_api.get_camera_info(camera_id) if camera_id else None
        entities.append(
            RTKeySwitchEntity(
                hass, config_entry, cameras_api, device_info, camera_info
            )
        )
    migrate_legacy_entities(hass, config_entry, "switch", entities)
    async_add_entities(entities)


class RTKeySwitchEntity(SwitchEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        cameras_api: RTKeyCamerasApi,
        device_info: dict,
        camera_info: dict | None,
    ) -> None:
        super().__init__()
        self.hass = hass
        self.config_entry_id = config_entry.entry_id
        self.cameras_api = cameras_api
        self.intercom_id = str(device_info["id"])
        self.camera_id = device_info.get("camera_id") or None
        title = camera_info["title"] if camera_info else (
            device_info.get("name_by_company") or self.intercom_id
        )
        self.device_name = self.cameras_api.build_device_name(title)
        self.legacy_entity_id = legacy_entity_id("switch", self.device_name)
        self.entity_id = self.legacy_entity_id
        self._attr_unique_id = stable_unique_id(
            self.config_entry_id, "switch", self.intercom_id
        )
        self._attr_name = self.device_name
        self._attr_is_on = False
        self._cancel_auto_off = None
        self._command_lock = asyncio.Lock()
        self._removed = False

    @callback
    def _cancel_pulse(self) -> None:
        if self._cancel_auto_off is not None:
            self._cancel_auto_off()
            self._cancel_auto_off = None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Send a single open command; the switch represents an accepted pulse."""
        async with self._command_lock:
            if self._removed:
                return
            # The API raises HomeAssistantError on failure. Never report success
            # or schedule a new pulse unless it accepted the command.
            await self.cameras_api.open_intercom(self.intercom_id)
            if self._removed:
                return
            self._cancel_pulse()
            self._attr_is_on = True
            self.async_write_ha_state()
            self._cancel_auto_off = async_call_later(self.hass, 5, self.auto_turn_off)

    async def async_turn_off(self, **kwargs: Any) -> None:
        # There is no physical close operation in this integration.
        async with self._command_lock:
            self._cancel_pulse()
            self._attr_is_on = False
            if not self._removed:
                self.async_write_ha_state()

    @callback
    def auto_turn_off(self, now: datetime) -> None:
        self._cancel_auto_off = None
        self._attr_is_on = False
        if not self._removed:
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        self._removed = True
        self._cancel_pulse()
        await super().async_will_remove_from_hass()

    @property
    def device_info(self) -> DeviceInfo:
        return {
            "identifiers": {
                (DOMAIN, f"{self.config_entry_id}_{self.camera_id or self.intercom_id}")
            },
            "name": self.device_name,
        }
