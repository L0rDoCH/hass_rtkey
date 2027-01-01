import datetime

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_time_interval

from . import DOMAIN, RTKeyCamerasApi, TOKEN_REFRESH_BUFFER
from .identity import legacy_entity_id, migrate_legacy_entities, stable_unique_id


async def async_setup_entry(hass, config_entry, async_add_entities):
    cameras_api = hass.data[config_entry.entry_id]["cameras_api"]
    cameras_info = await cameras_api.get_cameras_info()
    entities = [
        RTKeyCamera(hass, config_entry, cameras_api, camera_info)
        for camera_info in cameras_info["data"]["items"]
    ]
    migrate_legacy_entities(hass, config_entry, "camera", entities)
    async_add_entities(entities)


class RTKeyCamera(Camera):
    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        cameras_api: RTKeyCamerasApi,
        camera_info: dict,
    ) -> None:
        super().__init__()
        self.hass = hass
        self.config_entry_id = config_entry.entry_id
        self.cameras_api = cameras_api
        self.camera_id = str(camera_info["id"])
        self.device_name = cameras_api.build_device_name(camera_info["title"])
        self.legacy_entity_id = legacy_entity_id("camera", self.device_name)
        self.entity_id = self.legacy_entity_id
        self._attr_unique_id = stable_unique_id(
            self.config_entry_id, "camera", self.camera_id
        )
        self._attr_name = self.device_name
        self._attr_supported_features = CameraEntityFeature.STREAM

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._stream_refresh,
                datetime.timedelta(seconds=TOKEN_REFRESH_BUFFER),
            )
        )

    async def _stream_refresh(self, now: datetime.datetime) -> None:
        # Inactive cameras need no network requests. Resolve a fresh token when
        # a stream is first requested or when its current URL changes.
        if self.stream is None:
            return
        url = await self.stream_source()
        if url is not None and self.stream is not None and self.stream.source != url:
            self.stream.update_source(url)

    async def stream_source(self) -> str | None:
        return await self.cameras_api.get_camera_stream_url(self.camera_id)

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        return await self.cameras_api.get_camera_image(self.camera_id)

    @property
    def device_info(self) -> DeviceInfo:
        return {
            "identifiers": {(DOMAIN, f"{self.config_entry_id}_{self.camera_id}")},
            "name": self.device_name,
        }
