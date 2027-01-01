"""Read-only consumption sensors for RT Key water meters."""

from datetime import timedelta
import logging
from urllib.parse import quote

from homeassistant.components.sensor import (
    SensorDeviceClass, SensorEntity, SensorStateClass,
)
from homeassistant.const import UnitOfVolume
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity, DataUpdateCoordinator, UpdateFailed,
)
from homeassistant.util import dt as dt_util

from . import DOMAIN, RTKeyAPIError
from .identity import stable_unique_id
from .water import WaterMeterClient

_LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL = timedelta(minutes=60)

WATER_NAMES = {"COLD_WATER": "Холодная вода", "HOT_WATER": "Горячая вода"}


class WaterMeterCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, config_entry, client):
        super().__init__(
            hass, _LOGGER, config_entry=config_entry,
            name="RT Key water meter report", update_interval=SCAN_INTERVAL,
        )
        self.client = client

    async def _async_update_data(self):
        try:
            # The report takes a date, not the current timestamp. Use HA's
            # configured home timezone rather than UTC or the host timezone.
            return await self.client.get_readings(dt_util.now().date())
        except RTKeyAPIError as err:
            # RTKeyAPIError contains sanitized diagnostics only.
            raise UpdateFailed(str(err)) from None


async def async_setup_entry(hass, config_entry, async_add_entities):
    api = hass.data[config_entry.entry_id]["cameras_api"]
    coordinator = WaterMeterCoordinator(hass, config_entry, WaterMeterClient(api))
    added = set()

    @callback
    def add_new_sensors():
        # A first access error or an account without meters must not prevent
        # cameras, doors, or barriers from loading. A later successful refresh
        # can discover sensors even if there were none during setup.
        if not coordinator.last_update_success:
            return
        entities = []
        for key, reading in (coordinator.data or {}).items():
            if key not in added:
                added.add(key)
                entities.append(RTKeyWaterSensor(coordinator, config_entry, reading))
        if entities:
            async_add_entities(entities)

    config_entry.async_on_unload(coordinator.async_add_listener(add_new_sensors))
    # Do not delay or fail camera/door/barrier setup while this optional API is
    # unavailable. The listener adds entities after the first successful report.
    # HA cancels the startup task and unsubscribes the listener on entry unload.
    config_entry.async_create_background_task(
        hass, coordinator.async_refresh(), "rtkey_water_initial_refresh"
    )


class RTKeyWaterSensor(CoordinatorEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.WATER
    _attr_native_unit_of_measurement = UnitOfVolume.CUBIC_METERS
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_has_entity_name = True

    def __init__(self, coordinator, config_entry, reading):
        super().__init__(coordinator)
        self._entry_id = config_entry.entry_id
        self._key = reading.key
        self._meter = reading
        self._attr_unique_id = stable_unique_id(
            self._entry_id, "sensor",
            f"water:{quote(reading.device_id, safe='')}:{quote(reading.indicator_id, safe='')}"
        )
        self._attr_name = WATER_NAMES[reading.metric_type]

    @property
    def _reading(self):
        return (self.coordinator.data or {}).get(self._key)

    @property
    def available(self):
        reading = self._reading
        return super().available and reading is not None and reading.value is not None

    @property
    def native_value(self):
        reading = self._reading
        return reading.value if self.available and reading is not None else None

    @property
    def extra_state_attributes(self):
        reading = self._reading
        return {"last_reading_date": reading.synced_at} if reading and reading.synced_at else {}

    @property
    def device_info(self) -> DeviceInfo:
        info = {
            "identifiers": {(DOMAIN, f"{self._entry_id}:water:{self._meter.device_id}")},
            "name": self._meter.model or "Счётчик воды",
        }
        if self._meter.model:
            info["model"] = self._meter.model
        if self._meter.serial_number:
            info["serial_number"] = self._meter.serial_number
        return info
