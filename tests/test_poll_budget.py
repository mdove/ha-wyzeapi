"""Tests for the polling tiers and the camera still image.

Nothing here calls Wyze or the network: services and downloads are mocks.
"""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from wyzeapy.services.base_service import BaseService
from wyzeapy.services.camera_service import Camera, CameraService
from wyzeapy.services.switch_service import Switch
from wyzeapy.services.thermostat_service import Thermostat
from wyzeapy.types import Event

from custom_components.wyzeapi import camera as camera_module
from custom_components.wyzeapi.camera import WyzeCamera
from custom_components.wyzeapi.climate import WyzeThermostat
from custom_components.wyzeapi.const import DOMAIN
from custom_components.wyzeapi.poll_budget import (
    DATA_POLL_SETTINGS,
    POLL_TIERS,
    PollSettings,
    apply_poll_settings,
    poll_interval,
)
from custom_components.wyzeapi.sensor import WyzePlugEnergySensor
from custom_components.wyzeapi.switch import WyzeSwitch


def test_default_tiers() -> None:
    assert POLL_TIERS["camera"] == 300
    assert POLL_TIERS["switch"] == 30
    assert POLL_TIERS["plug_energy"] == 600
    assert POLL_TIERS["thermostat"] == 120
    assert POLL_TIERS["room_sensor"] == 120
    assert POLL_TIERS["light"] == 60
    assert POLL_TIERS["lock"] == 10  # unchanged from upstream
    settings = PollSettings()
    assert settings.max_slots == 100
    assert settings.camera_event_ttl == 120


def test_options_override_tiers_and_devices() -> None:
    settings = PollSettings.from_options(
        {
            "poll_tiers": {"camera": 900, "bogus": 5, "light": "nope"},
            "poll_overrides": {"aa:bb:cc": 15, "dd": 0},
            "poll_max_slots": 80,
        }
    )
    assert settings.interval("camera") == 900
    assert settings.interval("light") == 60  # invalid value ignored
    assert settings.interval("switch", "AA:BB:CC") == 15  # per-device override
    assert settings.interval("switch", "DD") == 30  # 0 rejected
    assert settings.max_slots == 80
    assert "bogus" not in settings.tiers


def test_poll_interval_without_settings_uses_defaults() -> None:
    assert poll_interval(SimpleNamespace(data={}), "thermostat") == 120
    assert poll_interval(None, "switch") == 30


def test_apply_poll_settings_configures_wyzeapy() -> None:
    hass = SimpleNamespace(data={})
    old_ttl = CameraService._event_cache.ttl
    old_worker = CameraService._worker_loop_interval
    try:
        apply_poll_settings(
            hass,
            PollSettings.from_options(
                {
                    "poll_max_slots": 90,
                    "camera_event_ttl": 60,
                    "camera_motion_interval": 45,
                }
            ),
        )
        assert BaseService._update_manager.slot_limit() == 90
        assert CameraService._event_cache.ttl == 60
        assert CameraService._worker_loop_interval == 45
        assert hass.data[DOMAIN][DATA_POLL_SETTINGS].max_slots == 90
    finally:
        BaseService._update_manager.set_max_slots(100)
        CameraService.configure_events(ttl=old_ttl, worker_interval=old_worker)


def _hass(options: dict | None = None) -> Any:
    hass = SimpleNamespace(data={DOMAIN: {}})
    hass.data[DOMAIN][DATA_POLL_SETTINGS] = PollSettings.from_options(options)
    return hass


def _service() -> Mock:
    return Mock(register_updater=Mock(), start_update_manager=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("device", "expected"),
    [
        (Camera({"mac": "CAM1", "product_type": "Camera", "nickname": "c"}), 300),
        (Switch({"mac": "PLUG1", "product_type": "Plug", "nickname": "p"}), 30),
    ],
)
async def test_switch_entities_register_with_their_tier(device, expected) -> None:
    service = _service()
    entity = WyzeSwitch(service, device)
    entity.hass = _hass()
    await entity.async_added_to_hass()
    assert service.register_updater.call_args.args[1] == expected


@pytest.mark.asyncio
async def test_per_device_override_reaches_the_updater() -> None:
    service = _service()
    entity = WyzeSwitch(service, Switch({"mac": "PLUG1", "product_type": "Plug"}))
    entity.hass = _hass({"poll_overrides": {"PLUG1": 15}})
    await entity.async_added_to_hass()
    assert service.register_updater.call_args.args[1] == 15


@pytest.mark.asyncio
async def test_thermostat_registers_at_120s() -> None:
    service = _service()
    entity = WyzeThermostat(
        service, Thermostat({"mac": "T1", "product_type": "Thermostat"})
    )
    entity.hass = _hass()
    await entity.async_added_to_hass()
    assert service.register_updater.call_args.args[1] == 120


@pytest.mark.asyncio
async def test_plug_energy_registers_at_600s() -> None:
    service = _service()
    entity = WyzePlugEnergySensor(
        Switch({"mac": "PLUG1", "product_type": "Plug"}), service
    )
    entity.hass = _hass()
    entity.async_get_last_sensor_data = AsyncMock(return_value=None)
    entity.async_on_remove = Mock()
    camera_module_dispatch = Mock(return_value=Mock())
    import custom_components.wyzeapi.sensor as sensor_module

    original = sensor_module.async_dispatcher_connect
    sensor_module.async_dispatcher_connect = camera_module_dispatch
    try:
        await entity.async_added_to_hass()
    finally:
        sensor_module.async_dispatcher_connect = original
    assert service.register_updater.call_args.args[1] == 600


# --- still image ---------------------------------------------------------

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"


def _event(
    mac: str, ts: int, event_id: str, url: str | None = "https://cdn.example/e.jpg"
):
    files = [{"type": 2, "url": "https://cdn.example/clip.mp4"}]
    if url is not None:
        files.append({"type": 1, "url": url, "en_algorithm": 0})
    return Event(
        {"event_id": event_id, "device_mac": mac, "event_ts": ts, "file_list": files}
    )


def _camera_entity(events: list[Event]) -> tuple[WyzeCamera, CameraService]:
    service = CameraService(auth_lib=Mock())
    service._event_cache = type(CameraService._event_cache)()  # isolated cache
    service._event_cache._events = events
    device = Camera(
        {"mac": "CAM1", "nickname": "Front", "product_model": "WYZE_CAKP2JFUS"}
    )
    entity = WyzeCamera(cast(Any, service), device)
    entity._async_fetch_thumbnail = AsyncMock(return_value=JPEG)
    return entity, service


@pytest.mark.asyncio
async def test_still_image_is_latest_event_for_this_camera() -> None:
    entity, _ = _camera_entity(
        [
            _event("OTHER", 999, "o1", "https://cdn.example/other.jpg"),
            _event("CAM1", 200, "e2", "https://cdn.example/new.jpg"),
            _event("CAM1", 100, "e1", "https://cdn.example/old.jpg"),
        ]
    )
    assert await entity.async_camera_image() == JPEG
    entity._async_fetch_thumbnail.assert_awaited_once_with(
        "https://cdn.example/new.jpg"
    )


@pytest.mark.asyncio
async def test_still_image_cached_per_event_id() -> None:
    entity, service = _camera_entity([_event("CAM1", 100, "e1")])
    for _ in range(5):
        assert await entity.async_camera_image() == JPEG
    assert entity._async_fetch_thumbnail.await_count == 1
    # A newer event is downloaded once.
    service._event_cache._events = [
        _event("CAM1", 200, "e2", "https://cdn.example/2.jpg")
    ]
    await entity.async_camera_image()
    await entity.async_camera_image()
    assert entity._async_fetch_thumbnail.await_count == 2


@pytest.mark.asyncio
async def test_still_image_none_without_events() -> None:
    entity, _ = _camera_entity([])
    assert await entity.async_camera_image() is None
    entity._async_fetch_thumbnail.assert_not_awaited()


@pytest.mark.asyncio
async def test_still_image_none_when_event_has_no_image() -> None:
    entity, _ = _camera_entity([_event("CAM1", 100, "e1", url=None)])
    assert await entity.async_camera_image() is None
    entity._async_fetch_thumbnail.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_download_is_not_retried_at_once(monkeypatch) -> None:
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(camera_module, "monotonic", lambda: clock.now)
    entity, _ = _camera_entity([_event("CAM1", 100, "e1")])
    entity._async_fetch_thumbnail = AsyncMock(return_value=None)
    assert await entity.async_camera_image() is None
    assert await entity.async_camera_image() is None
    assert entity._async_fetch_thumbnail.await_count == 1
    clock.now += 301
    await entity.async_camera_image()
    assert entity._async_fetch_thumbnail.await_count == 2


class _FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def read(self) -> bytes:
        return self._body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [(200, JPEG, JPEG), (200, b"\x00encrypted", None), (403, b"denied", None)],
)
async def test_fetch_thumbnail_only_returns_jpeg(
    monkeypatch, status, body, expected
) -> None:
    session = Mock(get=Mock(return_value=_FakeResponse(status, body)))
    monkeypatch.setattr(camera_module, "async_get_clientsession", lambda hass: session)
    entity, _ = _camera_entity([])
    entity.hass = cast(Any, SimpleNamespace())
    assert (
        await WyzeCamera._async_fetch_thumbnail(entity, "https://cdn.example/x.jpg")
        == expected
    )


def test_thumbnail_request_sends_app_user_agent():
    """Wyze's image host returns 401 to aiohttp's default User-Agent."""
    from custom_components.wyzeapi import camera as cam_mod

    ua = cam_mod._THUMBNAIL_HEADERS["User-Agent"]
    assert "aiohttp" not in ua.lower() and "python" not in ua.lower()
    assert "homeassistant" not in ua.lower()
    import inspect

    src = inspect.getsource(cam_mod.WyzeCamera._async_fetch_thumbnail)
    assert "headers=_THUMBNAIL_HEADERS" in src
