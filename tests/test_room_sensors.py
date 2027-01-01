"""Tests for Wyze thermostat room sensors (paired Climate Sensors)."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from wyzeapy.exceptions import AccessTokenError, RefreshTokenError, UnknownApiError
from wyzeapy.services.thermostat_service import RoomSensor

from custom_components.wyzeapi import sensor as sensor_module
from custom_components.wyzeapi.const import CONF_CLIENT, DOMAIN
from custom_components.wyzeapi.coordinator import WyzeRoomSensorsCoordinator
from custom_components.wyzeapi.sensor import (
    WyzeRoomSensorBattery,
    WyzeRoomSensorHumidity,
    WyzeRoomSensorTemperature,
)

THERMOSTAT = SimpleNamespace(mac="THERM123", nickname="Hall", product_model="CO_EA1")


def _room_sensor(mac: str) -> RoomSensor:
    return RoomSensor(
        {
            "device_id": mac,
            "parent_device_id": THERMOSTAT.mac,
            "device_setting": {"device_name": f"Room {mac}"},
            "device_params": {
                "temperature": "7012",
                "humidity": "41",
                "battery": "3",
                "iot_state": "connected",
            },
        }
    )


def _service(**methods: AsyncMock) -> asyncio.Future:
    future = asyncio.Future()
    future.set_result(SimpleNamespace(**methods))
    return future


class _FakeCoordinator:
    """Stands in for WyzeRoomSensorsCoordinator during platform setup."""

    result: dict | None = None
    last_interval: int | None = None

    def __init__(
        self, hass, config_entry, thermostat_service, thermostat, interval_seconds=None
    ):
        _FakeCoordinator.last_interval = interval_seconds
        self.data = None
        self.last_update_success = False

    async def async_refresh(self):
        if self.result is not None:
            self.data = self.result
            self.last_update_success = True


async def _setup(monkeypatch, result) -> list:
    _FakeCoordinator.result = result
    monkeypatch.setattr(sensor_module, "WyzeRoomSensorsCoordinator", _FakeCoordinator)
    client = SimpleNamespace(
        lock_service=_service(get_locks=AsyncMock(return_value=[])),
        camera_service=_service(get_cameras=AsyncMock(return_value=[])),
        switch_usage_service=_service(get_switches=AsyncMock(return_value=[])),
        irrigation_service=_service(get_irrigations=AsyncMock(return_value=[])),
        air_purifier_service=_service(get_air_purifiers=AsyncMock(return_value=[])),
        thermostat_service=_service(
            get_thermostats=AsyncMock(return_value=[THERMOSTAT])
        ),
    )
    config_entry = SimpleNamespace(entry_id="entry-id")
    hass = SimpleNamespace(
        data={DOMAIN: {config_entry.entry_id: {CONF_CLIENT: client}}}
    )
    async_add_entities = Mock()
    await sensor_module.async_setup_entry(hass, config_entry, async_add_entities)
    entities, _ = async_add_entities.call_args.args
    return entities


@pytest.mark.asyncio
async def test_setup_creates_three_entities_per_room_sensor(monkeypatch) -> None:
    sensors = {"S1": _room_sensor("S1"), "S2": _room_sensor("S2")}
    entities = await _setup(monkeypatch, sensors)

    assert len(entities) == 6
    by_uid = {e.unique_id: e for e in entities}
    assert set(by_uid) == {
        f"{mac}.{kind}"
        for mac in ("S1", "S2")
        for kind in ("temperature", "humidity", "battery")
    }
    temp = by_uid["S1.temperature"]
    assert isinstance(temp, WyzeRoomSensorTemperature)
    assert temp.native_value == pytest.approx(70.12)
    assert isinstance(by_uid["S1.humidity"], WyzeRoomSensorHumidity)
    assert by_uid["S1.humidity"].native_value == 41
    battery = by_uid["S1.battery"]
    assert isinstance(battery, WyzeRoomSensorBattery)
    assert battery.native_value == 50
    assert battery.extra_state_attributes["battery_level_raw"] == "HALF"
    info = temp.device_info
    assert info["name"] == "Room S1"
    assert info["identifiers"] == {(DOMAIN, "S1")}


@pytest.mark.asyncio
async def test_room_sensors_poll_at_their_tier(monkeypatch) -> None:
    # One call per thermostat every 120 s (was 60 s); see poll_budget.POLL_TIERS.
    await _setup(monkeypatch, {"S1": _room_sensor("S1")})
    assert _FakeCoordinator.last_interval == 120


@pytest.mark.asyncio
async def test_setup_skips_thermostat_when_first_fetch_fails(monkeypatch) -> None:
    assert await _setup(monkeypatch, None) == []


def _coordinator(get_room_sensors: AsyncMock) -> WyzeRoomSensorsCoordinator:
    coordinator = object.__new__(WyzeRoomSensorsCoordinator)
    coordinator._thermostat_service = SimpleNamespace(get_room_sensors=get_room_sensors)
    coordinator._thermostat = THERMOSTAT
    return coordinator


@pytest.mark.asyncio
async def test_coordinator_keys_sensors_by_mac() -> None:
    coordinator = _coordinator(AsyncMock(return_value=[_room_sensor("S1")]))
    data = await coordinator._async_update_data()
    assert list(data) == ["S1"]


@pytest.mark.asyncio
async def test_coordinator_rejected_refresh_token_starts_reauth() -> None:
    coordinator = _coordinator(AsyncMock(side_effect=RefreshTokenError("rejected")))
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [AccessTokenError("expired"), UnknownApiError({"code": 9999})]
)
async def test_coordinator_transient_errors_are_update_failed(error) -> None:
    coordinator = _coordinator(AsyncMock(side_effect=error))
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


def test_device_info_links_to_thermostat_device(monkeypatch) -> None:
    """The room sensor device hangs off the thermostat via via_device_id."""
    registry = Mock()
    registry.async_get_device_by_identifier.return_value = SimpleNamespace(
        id="thermostat-device-id"
    )
    monkeypatch.setattr(sensor_module.dr, "async_get", lambda hass: registry)
    coordinator = SimpleNamespace(data={"S1": _room_sensor("S1")})
    entity = WyzeRoomSensorTemperature(coordinator, THERMOSTAT, "S1")
    entity.hass = Mock()
    entity.platform = SimpleNamespace(config_entry=SimpleNamespace(entry_id="eid"))

    info = entity.device_info

    registry.async_get_device_by_identifier.assert_called_once_with(
        (DOMAIN, THERMOSTAT.mac), "eid"
    )
    assert info.via_device_id == "thermostat-device-id"
    assert info.get("via_device") is None
