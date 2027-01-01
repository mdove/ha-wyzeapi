"""How often each kind of Wyze device is refreshed from the Wyze cloud.

Wyze rate-limits the account, so every refresh counts. POLL_TIERS is the one
table of default intervals; add a tier here to give a group of devices its
own "more often / less often" rate. Config-entry options can override it:

- ``poll_tiers``: ``{tier: seconds}`` replaces a tier's default.
- ``poll_overrides``: ``{device_mac: seconds}`` for one device.
- ``poll_max_slots``: device updates allowed per 300 s for the whole account
  in this process. When devices don't fit, wyzeapy slows the slowest tiers
  first, so fast tiers (switches/plugs) keep their rate longest.
- ``camera_event_ttl``: seconds one account-wide camera event list is reused.
- ``camera_motion_interval``: seconds between motion-sensor event checks.

There is no options page for these yet; they can be set through the config
entry's options (the keys above) and take effect on reload.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
from types import MappingProxyType
from typing import Any

from homeassistant.core import HomeAssistant
from wyzeapy.services.base_service import BaseService
from wyzeapy.services.camera_service import CameraService

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Seconds between cloud refreshes, per kind of device.
POLL_TIERS: Mapping[str, int] = MappingProxyType(
    {
        # Camera power/siren/floodlight state. Events and motion come from the
        # shared event list (camera_event_ttl / camera_motion_interval).
        "camera": 300,
        # Plugs, outdoor plugs (they drive snow melters) and wall switches.
        "switch": 30,
        # Plug energy / usage history.
        "plug_energy": 600,
        "thermostat": 120,
        # Climate sensors paired with a thermostat (one call per thermostat).
        "room_sensor": 120,
        "light": 60,
        # Unchanged from upstream.
        "lock": 10,
        "air_purifier": 30,
        "irrigation": 30,
    }
)

DEFAULT_MAX_SLOTS = 100  # device updates per 300 s, about 20 a minute
DEFAULT_CAMERA_EVENT_TTL = 120
DEFAULT_CAMERA_MOTION_INTERVAL = 30

CONF_POLL_TIERS = "poll_tiers"
CONF_POLL_OVERRIDES = "poll_overrides"
CONF_POLL_MAX_SLOTS = "poll_max_slots"
CONF_CAMERA_EVENT_TTL = "camera_event_ttl"
CONF_CAMERA_MOTION_INTERVAL = "camera_motion_interval"
POLL_OPTION_KEYS = (
    CONF_POLL_TIERS,
    CONF_POLL_OVERRIDES,
    CONF_POLL_MAX_SLOTS,
    CONF_CAMERA_EVENT_TTL,
    CONF_CAMERA_MOTION_INTERVAL,
)

DATA_POLL_SETTINGS = "poll_settings"


def _positive_int(value: Any, name: str) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        _LOGGER.warning("Ignoring Wyze poll option %s=%r: not a number", name, value)
        return None
    if number < 1:
        _LOGGER.warning("Ignoring Wyze poll option %s=%r: must be >= 1", name, value)
        return None
    return number


@dataclass(frozen=True)
class PollSettings:
    """Resolved polling settings for one Home Assistant process."""

    tiers: Mapping[str, int] = POLL_TIERS
    overrides: Mapping[str, int] = field(default_factory=dict)
    max_slots: int = DEFAULT_MAX_SLOTS
    camera_event_ttl: int = DEFAULT_CAMERA_EVENT_TTL
    camera_motion_interval: int = DEFAULT_CAMERA_MOTION_INTERVAL

    @classmethod
    def from_options(cls, options: Mapping[str, Any] | None) -> PollSettings:
        options = options or {}
        tiers = dict(POLL_TIERS)
        for tier, seconds in (options.get(CONF_POLL_TIERS) or {}).items():
            if tier not in POLL_TIERS:
                _LOGGER.warning("Ignoring unknown Wyze poll tier %r", tier)
                continue
            if (value := _positive_int(seconds, tier)) is not None:
                tiers[tier] = value
        overrides = {}
        for mac, seconds in (options.get(CONF_POLL_OVERRIDES) or {}).items():
            if (value := _positive_int(seconds, mac)) is not None:
                overrides[str(mac).upper()] = value

        def scalar(key: str, default: int) -> int:
            if key not in options:
                return default
            value = _positive_int(options[key], key)
            return default if value is None else value

        return cls(
            tiers=MappingProxyType(tiers),
            overrides=MappingProxyType(overrides),
            max_slots=scalar(CONF_POLL_MAX_SLOTS, DEFAULT_MAX_SLOTS),
            camera_event_ttl=scalar(CONF_CAMERA_EVENT_TTL, DEFAULT_CAMERA_EVENT_TTL),
            camera_motion_interval=scalar(
                CONF_CAMERA_MOTION_INTERVAL, DEFAULT_CAMERA_MOTION_INTERVAL
            ),
        )

    def interval(self, tier: str, mac: str | None = None) -> int:
        """Seconds between refreshes for a device: its override, else its tier."""
        if mac is not None and (seconds := self.overrides.get(mac.upper())):
            return seconds
        return self.tiers.get(tier, POLL_TIERS[tier])


def get_poll_settings(hass: HomeAssistant | None) -> PollSettings:
    data = getattr(hass, "data", None) or {}
    return data.get(DOMAIN, {}).get(DATA_POLL_SETTINGS) or PollSettings()


def poll_interval(hass: HomeAssistant | None, tier: str, mac: str | None = None) -> int:
    """Seconds between cloud refreshes for this device (see POLL_TIERS)."""
    return get_poll_settings(hass).interval(tier, mac)


def apply_poll_settings(hass: HomeAssistant, settings: PollSettings) -> None:
    """Store the settings and push the budget and event timing to wyzeapy.

    wyzeapy's scheduler and event cache are shared by the whole process, so
    these are process-wide, like the Wyze account they protect.
    """
    hass.data.setdefault(DOMAIN, {})[DATA_POLL_SETTINGS] = settings
    BaseService.set_update_budget(settings.max_slots)
    CameraService.configure_events(
        ttl=settings.camera_event_ttl,
        worker_interval=settings.camera_motion_interval,
    )
