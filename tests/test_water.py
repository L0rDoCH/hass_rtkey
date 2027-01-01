"""Offline tests for RT Key meter discovery, reading, and HA sensor behavior."""

from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import requests

from custom_components.rtkey import (
    CONF_CAMERA_IMAGE_REFRESH_INTERVAL, CONF_NAME, CONF_TOKEN,
    RTKeyAPIError, RTKeyCamerasApi,
)
from custom_components.rtkey.sensor import (
    RTKeyWaterSensor, SCAN_INTERVAL, WaterMeterCoordinator, async_setup_entry,
)
from custom_components.rtkey.water import (
    DEVICE_LIST_URL, PROFILE_URL, REPORT_URL, Meter, WaterMeterClient,
    WaterReading, authorized_rooms, parse_meters, parse_report,
)
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfVolume
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed


class FakeHass:
    def __init__(self):
        self.data = {}

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def response(payload=None, *, content=None, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode() if content is None else content
    result.headers["Content-Type"] = "application/json"
    return result


def profile(*rooms):
    buildings = [
        {"fiasId": fias, "entrances": [{"floors": [{"flats": [{"name": room}]}]}]}
        for fias, room in rooms
    ]
    return {"data": {"buildings": buildings}}


def meter_item(device_id=1001, *, indicator="indicator-1", unit="M3", **kwargs):
    return {"result": {"data": {
        "id": device_id, "serialNumber": "SYNTHETIC-SERIAL",
        "model": "Mock meter",
        "indicators": [{"id": indicator, "unitType": unit}],
        **kwargs,
    }}}


def report_row(
    device_id=1001, indicator="indicator-1", kind="COLD_WATER",
    value=42.3754, time="2026-03-15",
):
    return {"deviceId": device_id, "metricType": kind,
            "values": [{"indicatorId": indicator, "value": value, "syncedAt": time}]}


def entry():
    return SimpleNamespace(
        entry_id="test-entry",
        data={CONF_NAME: "Test"},
        options={CONF_TOKEN: "mock-token", CONF_CAMERA_IMAGE_REFRESH_INTERVAL: 2},
        async_on_unload=Mock(),
        async_create_background_task=Mock(),
    )


class MeterParserTests(unittest.TestCase):
    def test_profile_rooms_are_explicit_deduplicated_pairs_and_snake_case_supported(self):
        value = profile(("fias-a", "101"), ("fias-b", "203"), ("fias-a", "101"),
                        ("", "should-not-use"), ("fias-c", ""))
        self.assertEqual(authorized_rooms(value), [("fias-a", "101"), ("fias-b", "203")])
        value["data"]["buildings"][0]["fias_id"] = (
            value["data"]["buildings"][0].pop("fiasId")
        )
        self.assertEqual(authorized_rooms(value), [("fias-a", "101"), ("fias-b", "203")])
        self.assertEqual(authorized_rooms({"data": {"profile": value["data"]}}),
                         [("fias-a", "101"), ("fias-b", "203")])

    def test_json_array_pretty_array_and_ndjson_stream_with_result_data(self):
        one = meter_item()
        two = meter_item("1002", indicator="indicator-2")
        non_volume = meter_item("1003", unit="KWH")
        payload = [one, two, non_volume]
        for body in (
            json.dumps(payload).encode(),
            json.dumps(payload, indent=2).encode(),
            ("\n".join(json.dumps(item) for item in payload) + "\n").encode(),
        ):
            with self.subTest(body=body):
                meters = parse_meters(response(content=body))
                self.assertEqual(set(meters), {"1001", "1002"})
                self.assertEqual(meters["1001"].indicators, frozenset({"indicator-1"}))

    def test_malformed_stream_and_nested_error_never_silently_discover_unscoped_meters(self):
        for result in (
            [{"result": {"error": "access denied"}}],
            [{"data": {"id": "unscoped"}}],
            [meter_item("not-an-int")],
            [meter_item(-1)],
            [meter_item(True)],
            [meter_item(2_147_483_648)],
            [meter_item("1234567890123456789012345")],
            [meter_item(), "bad row"],
            [meter_item(), meter_item(indicator="different-indicator")],
        ):
            with self.subTest(result=result), self.assertRaises(RTKeyAPIError):
                parse_meters(response(result))
        with self.assertRaises(RTKeyAPIError):
            parse_meters(response(content=b"{bad json"))

    def test_report_only_reads_authorized_m3_indicators_and_water_metric_types(self):
        meters = {"1001": Meter("1001", "serial", "model", frozenset({"indicator-1"}))}
        rows = [
            report_row(value=140.0, time="2026-03-14"),
            report_row(value=42.3754),
            report_row(device_id="9999", value=999),
            report_row(indicator="unknown", value=999),
            report_row(kind="ELECTRICITY", value=999),
        ]
        result = parse_report({"data": {"devices": rows}}, meters)
        self.assertEqual(set(result), {("1001", "indicator-1")})
        self.assertAlmostEqual(result[("1001", "indicator-1")].value, 42.3754)
        self.assertEqual(result[("1001", "indicator-1")].synced_at, "2026-03-15")

    def test_missing_bad_and_conflicting_readings_are_not_zero(self):
        meters = {"1001": Meter("1001", None, None, frozenset({"indicator-1"}))}
        for value in (None, True, float("nan"), float("inf"), -1, "invalid"):
            result = parse_report({"data": {"devices": [report_row(value=value)]}}, meters)
            self.assertIsNone(result[("1001", "indicator-1")].value)
            self.assertIsNone(result[("1001", "indicator-1")].synced_at)
        empty = dict(report_row(), values=[])
        result = parse_report({"data": {"devices": [empty]}}, meters)
        self.assertIsNone(result[("1001", "indicator-1")].value)
        result = parse_report({"data": {"devices": [report_row(value=0.0)]}}, meters)
        self.assertEqual(result[("1001", "indicator-1")].value, 0.0)
        self.assertFalse(parse_report({"data": {"devices": [
            report_row(value=100), report_row(value=101),
        ]}}, meters))
        # Two conflicting old observations do not hide a valid later reading.
        result = parse_report({"data": {"devices": [
            report_row(value=100, time="2026-03-14"),
            report_row(value=101, time="2026-03-14"),
            report_row(value=102),
        ]}}, meters)
        self.assertEqual(result[("1001", "indicator-1")].value, 102)


class WaterClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.api = RTKeyCamerasApi(FakeHass(), entry())
        self.client = WaterMeterClient(self.api)

    async def test_only_exact_profile_flat_filters_and_report_device_ids_are_requested(self):
        p = profile(("fias-a", "101"), ("fias-b", "203"), ("fias-a", "101"))
        with (
            patch("requests.get", side_effect=[
                response(p),
                response([meter_item(), meter_item("1003", unit="KWH")]),
                response([meter_item(), meter_item("1002", indicator="indicator-2")]),
            ]) as get,
            patch("requests.post", return_value=response({"data": {"devices": [
                report_row(), report_row(device_id="1002", indicator="indicator-2",
                                         kind="HOT_WATER", value=8.125),
            ]}})) as post,
        ):
            readings = await self.client.get_readings(date(2026, 3, 15))
        self.assertEqual(len(readings), 2)
        self.assertEqual(get.call_count, 3)
        self.assertEqual(get.call_args_list[0].args[0], PROFILE_URL)
        for args, (fias, room) in zip(get.call_args_list[1:], [("fias-a", "101"), ("fias-b", "203")]):
            self.assertEqual(args.args[0], DEVICE_LIST_URL)
            self.assertEqual(dict(args.kwargs["params"]), {
                "filter.roomNumbers": room, "filter.statusTypes": "ACTIVE",
                "filter.roomLabels": "Квартира", "filter.fiasIds": fias,
                "filter.types": "METERING_DEVICE",
            })
            self.assertFalse(args.kwargs["allow_redirects"])
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], REPORT_URL)
        self.assertEqual(post.call_args.kwargs["json"], {
            "dateAt": "2026-03-15", "deviceIds": [1001, 1002], "metricTypes": [],
        })
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer mock-token"})

    async def test_no_authorized_rooms_no_meter_queries_and_no_report(self):
        with (
            patch("requests.get", return_value=response(profile())) as get,
            patch("requests.post") as post,
        ):
            self.assertEqual(await self.client.get_readings(date(2026, 3, 15)), {})
        get.assert_called_once()
        post.assert_not_called()

    async def test_no_m3_indicators_no_report(self):
        with (
            patch("requests.get", side_effect=[
                response(profile(("fias", "101"))),
                response([meter_item(unit="KWH")]),
            ]),
            patch("requests.post") as post,
        ):
            self.assertEqual(await self.client.get_readings(date(2026, 3, 15)), {})
        post.assert_not_called()

    async def test_unauthorized_profile_and_report_error_are_sanitized(self):
        with (
            patch("requests.get", return_value=response(status=403)) as get,
            patch("requests.post") as post,
            self.assertRaisesRegex(RTKeyAPIError, "HTTP 403"),
        ):
            await self.client.get_readings(date(2026, 3, 15))
        get.assert_called_once()
        post.assert_not_called()
        with (
            patch("requests.get", side_effect=[
                response(profile(("fias", "101"))), response([meter_item()]),
            ]),
            patch("requests.post", return_value=response({"error": "private reason"})) as post,
            self.assertRaisesRegex(RTKeyAPIError, "^RT Key returned a failed operation$"),
        ):
            await self.client.get_readings(date(2026, 3, 15))
        post.assert_called_once()


class WaterSensorTests(unittest.IsolatedAsyncioTestCase):
    def reading(self):
        return WaterReading(
            device_id="1001", indicator_id="indicator-1", metric_type="COLD_WATER",
            model="Mock meter", serial_number="SYNTHETIC-SERIAL",
            value=42.3754, synced_at="2026-03-15",
        )

    async def test_sensor_has_stable_id_water_class_cubic_metres_and_unavailable_on_error(self):
        reading = self.reading()
        coordinator = SimpleNamespace(last_update_success=True, data={reading.key: reading})
        sensor = RTKeyWaterSensor(coordinator, entry(), reading)
        self.assertEqual(sensor.unique_id, "test-entry:sensor:water:1001:indicator-1")
        self.assertEqual(sensor.device_class, SensorDeviceClass.WATER)
        self.assertEqual(sensor.native_unit_of_measurement, UnitOfVolume.CUBIC_METERS)
        self.assertEqual(sensor.state_class, SensorStateClass.TOTAL_INCREASING)
        self.assertEqual(sensor.native_value, 42.3754)
        self.assertEqual(sensor.extra_state_attributes["last_reading_date"], "2026-03-15")
        self.assertEqual(SCAN_INTERVAL.total_seconds(), 3600)
        coordinator.last_update_success = False
        self.assertFalse(sensor.available)
        self.assertIsNone(sensor.native_value)
        coordinator.last_update_success = True
        coordinator.data = {}
        self.assertFalse(sensor.available)
        self.assertIsNone(sensor.native_value)

    async def test_coordinator_uses_home_date_and_wraps_only_sanitized_api_failure(self):
        client = SimpleNamespace(get_readings=AsyncMock(return_value={}))
        local = datetime(2026, 3, 15, 0, 30, tzinfo=timezone(timedelta(hours=3)))
        with (
            patch.object(DataUpdateCoordinator, "__init__", return_value=None),
            patch("custom_components.rtkey.sensor.dt_util.now", return_value=local),
        ):
            coordinator = WaterMeterCoordinator(FakeHass(), entry(), client)
            self.assertEqual(await coordinator._async_update_data(), {})
            client.get_readings.assert_awaited_once_with(date(2026, 3, 15))
            client.get_readings.side_effect = RTKeyAPIError("RT Key GET returned HTTP 403")
            with self.assertRaisesRegex(UpdateFailed, "^RT Key GET returned HTTP 403$"):
                await coordinator._async_update_data()

    async def test_sensor_platform_survives_first_error_and_adds_meter_when_access_returns(self):
        config_entry = entry()
        hass = FakeHass()
        hass.data[config_entry.entry_id] = {"cameras_api": RTKeyCamerasApi(hass, config_entry)}
        reading = self.reading()
        coordinator = SimpleNamespace(
            last_update_success=False, data=None, async_refresh=AsyncMock(),
            async_add_listener=Mock(return_value=Mock()),
        )
        add_entities = Mock()
        with patch("custom_components.rtkey.sensor.WaterMeterCoordinator", return_value=coordinator):
            await async_setup_entry(hass, config_entry, add_entities)
        add_entities.assert_not_called()
        config_entry.async_on_unload.assert_called_once()
        config_entry.async_create_background_task.assert_called_once()
        coordinator.async_refresh.assert_not_awaited()
        # Emulate HA running the already scheduled non-blocking task.
        await config_entry.async_create_background_task.call_args.args[1]
        coordinator.async_refresh.assert_awaited_once()
        listener = coordinator.async_add_listener.call_args.args[0]
        coordinator.last_update_success = True
        coordinator.data = {reading.key: reading}
        listener()
        listener()
        add_entities.assert_called_once()
        self.assertEqual(add_entities.call_args.args[0][0].unique_id,
                         "test-entry:sensor:water:1001:indicator-1")
