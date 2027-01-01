from datetime import datetime

from homeassistant.components.image import ImageEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import DOMAIN, RTKeyCamerasApi
from .identity import legacy_entity_id, migrate_legacy_entities, stable_unique_id


async def async_setup_entry(hass, config_entry, async_add_entities):
    cameras_api = hass.data[config_entry.entry_id]["cameras_api"]
    cameras_info = await cameras_api.get_cameras_info()
    entities = [
        RTKeyCameraImageEntity(hass, config_entry, cameras_api, camera_info)
        for camera_info in cameras_info["data"]["items"]
    ]
    migrate_legacy_entities(hass, config_entry, "image", entities)
    async_add_entities(entities)


class RTKeyCameraImageEntity(ImageEntity):
    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        cameras_api: RTKeyCamerasApi,
        camera_info: dict,
    ) -> None:
        super().__init__(hass)
        self.hass = hass
        self.config_entry_id = config_entry.entry_id
        self.cameras_api = cameras_api
        self.camera_id = str(camera_info["id"])
        self.device_name = cameras_api.build_device_name(camera_info["title"])
        self.legacy_entity_id = legacy_entity_id("image", self.device_name)
        self.entity_id = self.legacy_entity_id
        self.camera_image_refresh_interval = cameras_api.camera_image_refresh_interval
        self._attr_unique_id = stable_unique_id(
            self.config_entry_id, "image", self.camera_id
        )
        self._attr_name = self.device_name
        self._cancel_refresh = None
        self._removed = False

    async def async_image(self) -> bytes | None:
        result = await self.cameras_api.get_camera_image(self.camera_id)
        # One refresh callback per image entity, rather than one task per client.
        if not self._removed and self._cancel_refresh is None:
            self._cancel_refresh = async_call_later(
                self.hass, self.camera_image_refresh_interval, self.set_image_last_updated
            )
        return result

    @callback
    def set_image_last_updated(self, now: datetime) -> None:
        self._cancel_refresh = None
        if not self._removed:
            self._attr_image_last_updated = dt_util.utcnow()
            self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        self._removed = True
        if self._cancel_refresh is not None:
            self._cancel_refresh()
            self._cancel_refresh = None
        await super().async_will_remove_from_hass()

    @property
    def device_info(self) -> DeviceInfo:
        return {
            "identifiers": {(DOMAIN, f"{self.config_entry_id}_{self.camera_id}")},
            "name": self.device_name,
        }
