"""Shared RT Key API client and integration lifecycle."""

import asyncio
import functools
from io import BytesIO
import logging
import time
from urllib.parse import urlparse

import jwt
import requests
from PIL import Image, UnidentifiedImageError
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from transliterate import translit
import voluptuous as vol

DOMAIN = "rtkey"

PLATFORMS: list[Platform] = [Platform.IMAGE, Platform.CAMERA, Platform.SWITCH, Platform.SENSOR]

CONF_NAME = "name"
CONF_TOKEN = "token"
CONF_CAMERA_IMAGE_REFRESH_INTERVAL = "camera_image_refresh_interval"

DATA_SCHEMA = {
    vol.Required(CONF_NAME, default="Flat1"): str,
}

OPTIONS_SCHEMA = {
    vol.Required(CONF_TOKEN): str,
    vol.Required(CONF_CAMERA_IMAGE_REFRESH_INTERVAL, default=2): vol.All(
        int, vol.Range(min=1)
    ),
}

_LOGGER = logging.getLogger(DOMAIN)

TOKEN_REFRESH_BUFFER = 300
RATE_LIMIT_DELAY = 120
REQUEST_TIMEOUT = (5, 15)


class RTKeyAPIError(HomeAssistantError):
    """RT Key did not return a usable response."""


def _check_json_result(payload):
    """Reject explicit errors without assuming an undocumented success envelope."""
    if payload is False:
        raise RTKeyAPIError("RT Key returned a failed operation")
    if not isinstance(payload, dict):
        return
    if (
        payload.get("success") is False
        or payload.get("ok") is False
        or payload.get("error")
        or payload.get("errors")
        or payload.get("status") is False
        or payload.get("data") is False
        or payload.get("result") is False
    ):
        raise RTKeyAPIError("RT Key returned a failed operation")
    status = payload.get("status")
    if isinstance(status, str) and status.lower() in {
        "error", "failed", "failure", "denied", "forbidden", "unauthorized"
    }:
        raise RTKeyAPIError("RT Key returned a failed operation")
    for field in ("status", "code", "status_code"):
        value = payload.get(field)
        if isinstance(value, str) and value.isdigit():
            value = int(value)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 400:
            raise RTKeyAPIError("RT Key returned a failed operation")
    if isinstance(payload.get("data"), dict):
        _check_json_result(payload["data"])


def _json_payload(response):
    try:
        payload = response.json()
    except (ValueError, TypeError):
        raise RTKeyAPIError("RT Key returned invalid JSON") from None
    _check_json_result(payload)
    return payload


def _inventory_items(payload, item_key):
    """Validate the list before replacing any cached inventory."""
    try:
        items = payload["data"][item_key]
    except (KeyError, TypeError):
        raise RTKeyAPIError("RT Key returned an invalid device list") from None
    if not isinstance(items, list):
        raise RTKeyAPIError("RT Key returned an invalid device list")
    if any(not isinstance(item, dict) or not item.get("id") for item in items):
        raise RTKeyAPIError("RT Key returned a device without an ID")
    return items


def _token_expiry(token):
    try:
        # The token is not used as authentication locally. Only read its expiry.
        return int(jwt.decode(token, options={"verify_signature": False})["exp"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError, OverflowError):
        return 0


def _verified_image(response):
    """Only return actual decodable image bytes, not a JSON/HTML error page."""
    data = response.content
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
    if not data or (
        content_type and not content_type.startswith("image/")
        and content_type != "application/octet-stream"
    ):
        return None
    try:
        with Image.open(BytesIO(data)) as image:
            image.load()
            if image.format != "JPEG":
                # Both HA entities expose JPEG content; keep that contract if
                # RT Key returns a different valid bitmap format.
                converted = BytesIO()
                image.convert("RGB").save(converted, format="JPEG", quality=90)
                return converted.getvalue()
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError,
            Image.DecompressionBombError):
        return None
    return data


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    api = RTKeyCamerasApi(hass, config_entry)
    # transliterate lazily loads its language packs from disk.
    await hass.async_add_executor_job(api.build_device_name, "Камера")
    try:
        await api.get_cameras_info()
    except RTKeyAPIError as err:
        raise ConfigEntryNotReady(str(err)) from None
    hass.data[config_entry.entry_id] = {"cameras_api": api}
    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    res = await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)
    if res:
        hass.data[config_entry.entry_id]["cameras_api"].close()
        del hass.data[config_entry.entry_id]
    return res


class RTKeyCamerasApi:
    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        self.hass = hass
        self.token = config_entry.options.get(CONF_TOKEN) or config_entry.data[CONF_TOKEN]
        self.config_entry_name = config_entry.data[CONF_NAME]
        self.lock = asyncio.Lock()
        self.cached_cameras_info = None
        self.cached_cameras_info_timestamp = None
        self.camera_inventory_failed_at = None
        self.cached_camera_images = {}
        self.camera_image_expirations = {}
        self.closed = False
        self.cached_intercoms_info = None
        self.cached_barriers_info = None
        self.camera_image_locks = {}
        self.camera_image_refresh_interval = max(
            1, int(config_entry.options.get(CONF_CAMERA_IMAGE_REFRESH_INTERVAL, 2))
        )

    async def _request(
        self, method, url, *, headers, allow_redirects=True, params=None, json_body=None
    ):
        """One bounded HTTP request. Never expose URLs, headers or response bodies."""
        request = requests.get if method == "GET" else requests.post
        kwargs = {}
        if params is not None:
            kwargs["params"] = params
        if json_body is not None:
            kwargs["json"] = json_body
        try:
            response = await self.hass.async_add_executor_job(
                functools.partial(
                    request, url, headers=headers,
                    allow_redirects=allow_redirects, timeout=REQUEST_TIMEOUT,
                    **kwargs,
                )
            )
        except requests.exceptions.RequestException:
            # requests' exception text may itself contain a bearer URL.
            raise RTKeyAPIError(f"RT Key {method} request failed") from None
        if not 200 <= response.status_code < 300:
            raise RTKeyAPIError(f"RT Key {method} returned HTTP {response.status_code}")
        return response

    def _auth_headers(self):
        return {"Authorization": f"Bearer {self.token}"}

    async def get_cameras_info(self) -> dict:
        async with self.lock:
            if self.cached_cameras_info is not None:
                return self.cached_cameras_info

            if (
                self.camera_inventory_failed_at is not None
                and time.monotonic() - self.camera_inventory_failed_at < RATE_LIMIT_DELAY
            ):
                raise RTKeyAPIError("RT Key camera inventory temporarily unavailable")

            try:
                response = await self._request(
                    "GET",
                    "https://vc.key.rt.ru/api/v1/cameras?limit=100&offset=0",
                    headers=self._auth_headers(),
                )
                payload = _json_payload(response)
                items = _inventory_items(payload, "items")
                seen = set()
                cameras = []
                for item in items:
                    camera_id = str(item["id"])
                    if camera_id in seen:
                        continue
                    seen.add(camera_id)
                    camera = dict(item, id=camera_id)
                    if not isinstance(camera.get("title"), str):
                        raise RTKeyAPIError("RT Key returned a camera without a name")
                    for name in ("screenshot_token", "streamer_token"):
                        camera[name + "_exp"] = _token_expiry(camera.get(name))
                    cameras.append(camera)

            except RTKeyAPIError:
                self.camera_inventory_failed_at = time.monotonic()
                raise
            self.camera_inventory_failed_at = None

            # Do not publish a partially parsed or failed response.
            payload = {**payload, "data": {**payload["data"], "items": cameras}}
            self.cached_cameras_info = payload
            self.cached_cameras_info_timestamp = time.monotonic()
            return payload

    async def clear_cached_cameras_info(self) -> None:
        async with self.lock:
            if (
                self.cached_cameras_info is not None
                and time.monotonic() - self.cached_cameras_info_timestamp >= RATE_LIMIT_DELAY
            ):
                self.cached_cameras_info = None
                self.cached_cameras_info_timestamp = None

    async def get_camera_info(self, camera_id: str) -> dict | None:
        cameras_info = await self.get_cameras_info()
        return next(
            (item for item in cameras_info["data"]["items"] if item["id"] == str(camera_id)),
            None,
        )

    async def _camera_with_token(self, camera_id, token_name):
        camera = await self.get_camera_info(camera_id)
        now = int(time.time())
        if camera and camera[token_name + "_exp"] - now < TOKEN_REFRESH_BUFFER:
            await self.clear_cached_cameras_info()
            camera = await self.get_camera_info(camera_id)
        if not camera or camera[token_name + "_exp"] <= int(time.time()):
            return None
        return camera

    async def get_camera_image(self, camera_id: str) -> bytes | None:
        camera_id = str(camera_id)
        # One request per camera during a cache interval, even if both entities
        # (camera and image) request the same image simultaneously.
        async with self.camera_image_locks.setdefault(camera_id, asyncio.Lock()):
            if self.closed:
                return None
            cached = self.cached_camera_images.get(camera_id)
            if cached and time.monotonic() < cached[0]:
                return cached[1]
            self.cached_camera_images.pop(camera_id, None)
            old_expiration = self.camera_image_expirations.pop(camera_id, None)
            if old_expiration is not None:
                old_expiration.cancel()

            try:
                camera = await self._camera_with_token(camera_id, "screenshot_token")
                if not camera:
                    return None
                url = camera["screenshot_url_template"].format(
                    timestamp=int(time.time()), size="large",
                    cdn_token=camera["screenshot_token"],
                )
                response = await self._request(
                    "GET", url, headers={"X-UTOKEN": camera["user_token"]}
                )
                image = await self.hass.async_add_executor_job(_verified_image, response)
            except (RTKeyAPIError, KeyError, TypeError, ValueError):
                _LOGGER.debug("Could not retrieve RT Key camera image")
                return None

            if image is None:
                _LOGGER.debug("RT Key camera returned no valid image")
                return None

            if not self.closed:
                cached = (time.monotonic() + self.camera_image_refresh_interval, image)
                self.cached_camera_images[camera_id] = cached
                self.camera_image_expirations[camera_id] = (
                    asyncio.get_running_loop().call_later(
                        self.camera_image_refresh_interval,
                        self._expire_camera_image, camera_id, cached,
                    )
                )
            return image

    def _expire_camera_image(self, camera_id, cached):
        # A previous timer must not remove a newer image.
        if self.cached_camera_images.get(camera_id) is cached:
            self.cached_camera_images.pop(camera_id, None)
            self.camera_image_expirations.pop(camera_id, None)

    def close(self):
        self.closed = True
        for timer in self.camera_image_expirations.values():
            timer.cancel()
        self.camera_image_expirations.clear()
        self.cached_camera_images.clear()

    async def get_camera_stream_url(self, camera_id: str) -> str | None:
        try:
            camera = await self._camera_with_token(camera_id, "streamer_token")
            if not camera:
                return None
            camera_netloc = urlparse(camera["streamer_url"]).netloc
            if not camera_netloc:
                return None
            streamer_token = camera["streamer_token"]
        except (RTKeyAPIError, KeyError, TypeError, ValueError):
            _LOGGER.debug("Could not retrieve RT Key camera stream")
            return None
        return (
            f"https://{camera_netloc}/stream/{camera_id}/live.mp4"
            f"?mp4-fragment-length=0.5&mp4-use-speed=0&mp4-afiller=1"
            f"&token={streamer_token}"
        )

    def build_device_name(self, device_title) -> str:
        device_name = f"{self.config_entry_name} {device_title.lower()}"
        return translit(device_name, "ru", reversed=True).capitalize()

    async def _get_controls(self, kind, cache_name):
        async with self.lock:
            cached = getattr(self, cache_name)
            if cached is not None:
                return cached
            response = await self._request(
                "GET", f"https://household.key.rt.ru/api/v2/app/devices/{kind}",
                headers=self._auth_headers(),
            )
            payload = _json_payload(response)
            items = _inventory_items(payload, "devices")
            seen = set()
            devices = []
            for item in items:
                remote_id = str(item["id"])
                if remote_id in seen:
                    continue
                seen.add(remote_id)
                device = dict(item, id=remote_id)
                if device.get("camera_id"):
                    device["camera_id"] = str(device["camera_id"])
                devices.append(device)
            payload = {**payload, "data": {**payload["data"], "devices": devices}}
            setattr(self, cache_name, payload)
            return payload

    async def get_intercoms_info(self) -> dict:
        return await self._get_controls("intercom", "cached_intercoms_info")

    async def get_barriers_info(self) -> dict:
        return await self._get_controls("barrier", "cached_barriers_info")

    async def open_intercom(self, intercom_id) -> None:
        async with self.lock:
            # An open command is not idempotent. Do not retry it, and do not
            # follow redirects that could resend the POST to another endpoint.
            response = await self._request(
                "POST",
                f"https://household.key.rt.ru/api/v2/app/devices/{intercom_id}/open",
                headers=self._auth_headers(),
                allow_redirects=False,
            )
            if response.content:
                # A non-empty body must be valid JSON and must not report failure.
                payload = _json_payload(response)
                if payload is not None and payload is not True and not isinstance(payload, dict):
                    # An unexpected scalar or list is not proof of acceptance.
                    # Surface the unknown outcome without retrying the command.
                    raise RTKeyAPIError("RT Key returned an unrecognized open response")
