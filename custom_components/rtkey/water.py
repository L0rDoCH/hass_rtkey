"""Read-only RT Key water metering report client.

Endpoint and payload shapes match the RT Key web application's meter view.
No submission, saving, or updating of utility meter readings is implemented.
"""

from dataclasses import dataclass
from datetime import date, datetime, timezone
import json
import math

from . import RTKeyAPIError, RTKeyCamerasApi, _check_json_result, _json_payload

PROFILE_URL = "https://household.key.rt.ru/api/v3/app/users/current"
DEVICE_LIST_URL = "https://keyapis.key.rt.ru/telemetry_control/api/v1/device/list"
# Despite POST, this is the report-reading endpoint. Never send a measurement.
REPORT_URL = "https://keyapis.key.rt.ru/telemetry_metric/api/v1/measurement/report/fulldate"
WATER_TYPES = {"COLD_WATER", "HOT_WATER"}


def _field(obj, camel_case, snake_case=None):
    if not isinstance(obj, dict):
        return None
    if camel_case in obj:
        return obj[camel_case]
    return obj.get(snake_case) if snake_case else None


def _identifier(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    result = str(value).strip()
    return result or None


def _device_identifier(value):
    """RT Key report schema defines deviceIds as positive int32 values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        if not value.isascii() or not value.isdigit() or len(value) > 10:
            return None
        value = int(value)
    if not isinstance(value, int) or not 1 <= value <= 2_147_483_647:
        return None
    return str(value)


def _list(obj, field):
    values = _field(obj, field)
    if not isinstance(values, list):
        raise RTKeyAPIError("RT Key returned an invalid metering list")
    return values


def authorized_rooms(payload):
    """Return exact FIAS/room pairs from the authenticated user's profile only."""
    data = _field(payload, "data")
    # The official frontend transforms the response's data directly into
    # profile. Also accept the nested profile envelope used by some clients.
    profile = data if isinstance(data, dict) and "buildings" in data else _field(data, "profile")
    if not isinstance(profile, dict):
        raise RTKeyAPIError("RT Key returned an invalid user profile")
    rooms = set()
    for building in _list(profile, "buildings"):
        fias_id = _identifier(_field(building, "fiasId", "fias_id"))
        if not fias_id:
            continue
        for entrance in _list(building, "entrances"):
            for floor in _list(entrance, "floors"):
                for flat in _list(floor, "flats"):
                    room = _identifier(_field(flat, "name"))
                    if room:
                        rooms.add((fias_id, room))
    return sorted(rooms)


@dataclass(frozen=True)
class Meter:
    device_id: str
    serial_number: str | None
    model: str | None
    indicators: frozenset[str]


@dataclass(frozen=True)
class WaterReading:
    device_id: str
    indicator_id: str
    metric_type: str
    model: str | None
    serial_number: str | None
    value: float | None = None
    synced_at: str | None = None

    @property
    def key(self):
        return self.device_id, self.indicator_id


def _device_list_items(response):
    """Accept the normal JSON array or equivalent newline-delimited envelopes.

    The official streaming transport emits result envelopes, with the actual
    device in result.data. Reject unexpected rows instead of using an unscoped
    or partial set of device IDs.
    """
    try:
        payload = response.json()
    except (ValueError, TypeError):
        try:
            lines = response.content.decode("utf-8-sig").splitlines()
            payload = [
                json.loads(line.strip().rstrip(","))
                for line in lines if line.strip() not in ("", "[", "]")
            ]
        except (UnicodeError, ValueError, TypeError):
            raise RTKeyAPIError("RT Key returned invalid metering device JSON") from None
    if isinstance(payload, dict) and "result" in payload:
        payload = [payload]
    if not isinstance(payload, list):
        raise RTKeyAPIError("RT Key returned an invalid metering device list")

    for item in payload:
        if not isinstance(item, dict):
            raise RTKeyAPIError("RT Key returned an invalid metering device item")
        _check_json_result(item)
        result = item.get("result")
        if not isinstance(result, dict):
            raise RTKeyAPIError("RT Key returned an invalid metering result")
        _check_json_result(result)
        device = result.get("data")
        if not isinstance(device, dict):
            raise RTKeyAPIError("RT Key returned an invalid metering device")
        yield device


def parse_meters(response):
    meters = {}
    conflicts = set()
    for item in _device_list_items(response):
        device_id = _device_identifier(_field(item, "id"))
        if not device_id:
            raise RTKeyAPIError("RT Key returned an invalid metering device ID")
        status = _field(item, "statusType", "status_type")
        kind = _field(item, "type")
        if (status is not None and status != "ACTIVE") or (
            kind is not None and kind != "METERING_DEVICE"
        ):
            continue
        raw_indicators = _list(item, "indicators")
        indicators = frozenset(
            indicator_id
            for indicator in raw_indicators
            if _field(indicator, "unitType", "unit_type") == "M3"
            and (indicator_id := _identifier(_field(indicator, "id"))) is not None
        )
        if not indicators:
            continue
        meter = Meter(
            device_id=device_id,
            serial_number=_identifier(_field(item, "serialNumber", "serial_number")),
            model=_identifier(_field(item, "model")),
            indicators=indicators,
        )
        if device_id in meters and meters[device_id] != meter:
            conflicts.add(device_id)
        meters[device_id] = meter
    if conflicts:
        raise RTKeyAPIError("RT Key returned conflicting metering device identifiers")
    return meters


def _measurement_value(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _measurement_datetime(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def parse_report(payload, meters):
    """Join the report to known meters and M3 indicator IDs; never invent zero."""
    devices = _list(_field(payload, "data"), "devices")
    observations = {}
    metric_conflicts = set()
    value_conflicts = set()
    for item in devices:
        device_id = _device_identifier(_field(item, "deviceId", "device_id"))
        metric_type = _field(item, "metricType", "metric_type")
        meter = meters.get(device_id)
        if not meter or not isinstance(metric_type, str) or metric_type not in WATER_TYPES:
            continue
        values = _list(item, "values")
        matching_rows = []
        for value in values:
            indicator_id = _identifier(_field(value, "indicatorId", "indicator_id"))
            if indicator_id in meter.indicators:
                matching_rows.append((indicator_id, value))
        # With one known M3 indicator an empty report still identifies a sensor,
        # but not a reading. With multiple indicators, do not guess the ID.
        if not values and len(meter.indicators) == 1:
            matching_rows.append((next(iter(meter.indicators)), {}))

        for indicator_id, value in matching_rows:
            key = device_id, indicator_id
            timestamp = _field(value, "syncedAt", "synced_at")
            parsed = _measurement_datetime(timestamp)
            amount = _measurement_value(_field(value, "value"))
            if parsed is None or amount is None:
                parsed = None
                timestamp = None
                amount = None
            reading = WaterReading(
                device_id=device_id, indicator_id=indicator_id, metric_type=metric_type,
                model=meter.model, serial_number=meter.serial_number,
                value=amount, synced_at=timestamp,
            )
            previous = observations.get(key)
            if previous is None:
                observations[key] = (parsed, reading)
                continue
            previous_time, previous_reading = previous
            if previous_reading.metric_type != metric_type:
                metric_conflicts.add(key)
            elif parsed is not None and (previous_time is None or parsed > previous_time):
                observations[key] = (parsed, reading)
                value_conflicts.discard(key)
            elif parsed is not None and parsed == previous_time and amount != previous_reading.value:
                # The API provided different values for exactly the same timestamp.
                value_conflicts.add(key)
    return {
        key: reading for key, (_, reading) in observations.items()
        if key not in metric_conflicts and key not in value_conflicts
    }


class WaterMeterClient:
    def __init__(self, api: RTKeyCamerasApi):
        self.api = api

    async def get_readings(self, date_at: date) -> dict[tuple[str, str], WaterReading]:
        headers = self.api._auth_headers()
        profile = await self.api._request(
            "GET", PROFILE_URL, headers=headers, allow_redirects=False,
        )
        rooms = authorized_rooms(_json_payload(profile))

        meters = {}
        conflicts = set()
        for fias_id, room in rooms:
            # One request per authorized room; never query a whole building.
            # Dotted query keys match the official frontend serializer.
            params = [
                ("filter.roomNumbers", room),
                ("filter.statusTypes", "ACTIVE"),
                ("filter.roomLabels", "Квартира"),
                ("filter.fiasIds", fias_id),
                ("filter.types", "METERING_DEVICE"),
            ]
            response = await self.api._request(
                "GET", DEVICE_LIST_URL, headers=headers, params=params,
                allow_redirects=False,
            )
            for device_id, meter in parse_meters(response).items():
                if device_id in meters and meters[device_id] != meter:
                    conflicts.add(device_id)
                meters[device_id] = meter

        meters = {key: meter for key, meter in meters.items() if key not in conflicts}
        if not meters:
            return {}

        report = await self.api._request(
            "POST", REPORT_URL, headers=headers, allow_redirects=False,
            json_body={
                "dateAt": date_at.isoformat(),
                "deviceIds": sorted(int(device_id) for device_id in meters),
                "metricTypes": [],
            },
        )
        return parse_report(_json_payload(report), meters)
