"""Anonymous install census (on by default for new entries, can be turned off).

Posts a small fixed JSON message to the maintainer's own receiver, the same one the
Jullix integration uses. It never contains account data: no names, no location or
serial numbers, no credentials, no measurements. See the Privacy section of the README.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
import platform
from typing import Any
import uuid

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import __version__ as ha_version
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import (
    CENSUS_URL,
    CONF_ADVANCED_PANEL,
    CONF_DEMO_MODE,
    CONF_EI_ENABLE_CAPACITY_TRACKING,
    CONF_ENABLE_CENSUS,
    DATA_COORDINATOR,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = timedelta(hours=24)
# Reloads and restarts report too, and the receiver takes 5 messages a day per install.
# A bit under a day, so the daily timer is never skipped.
MIN_HEARTBEAT_GAP = timedelta(hours=20)
TIMEOUT = aiohttp.ClientTimeout(total=10)


def _locale(language: str | None) -> str:
    """``nl`` stays ``nl``, ``en-GB`` becomes ``en_GB``."""
    return (language or "unknown").replace("-", "_")[:16]


def _bucket(count: int) -> str:
    if count <= 1:
        return str(count)
    return "2-5" if count <= 5 else "6+"


def _features(entries: list[ConfigEntry]) -> list[str]:
    """Which optional parts are in use."""

    def used(option: str) -> bool:
        return any(entry.options.get(option) for entry in entries)

    features = {
        "reimbursement": used("reimbursement_rate_per_kwh"),
        "capacity_tracking": used(CONF_EI_ENABLE_CAPACITY_TRACKING),
        "advanced_panel": used(CONF_ADVANCED_PANEL),
        "demo_mode": used(CONF_DEMO_MODE),
    }
    return [name for name, on in features.items() if on]


class Census:
    """One census client per Home Assistant, whatever the number of accounts."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialise; the stored state is loaded on first use."""
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.census")
        self._state: dict[str, Any] | None = None
        self._lock = asyncio.Lock()
        self._unsub: CALLBACK_TYPE | None = None

    def _entries(self, without: str | None = None) -> list[ConfigEntry]:
        # A disabled entry counts as gone, like a removed one.
        entries = self.hass.config_entries.async_entries(DOMAIN, include_disabled=False)
        return [e for e in entries if e.entry_id != without]

    async def async_sync(self, removed: str | None = None) -> None:
        """Report, or say goodbye once when sharing was turned off or removed."""
        async with self._lock:
            entries = self._entries(removed)
            wanted = any(e.options.get(CONF_ENABLE_CENSUS, False) for e in entries)
            if self._state is None:
                self._state = await self._store.async_load() or {}
            if wanted:
                self._start_timer()
                await self._async_report(entries)
                return
            self._stop_timer()
            if self._state.get("enabled"):
                # One attempt, whether or not it arrives. The id stays, so sharing
                # again later is not counted as a new install.
                await self._async_send("goodbye", entries)
                self._state.pop("last_ping", None)
                await self._async_save(enabled=False)

    async def _async_report(self, entries: list[ConfigEntry]) -> None:
        assert self._state is not None
        if not self._state.get("enabled") or "install_id" not in self._state:
            self._state.setdefault("install_id", str(uuid.uuid4()))
            await self._async_save(enabled=True)
        version = await self._async_version()
        previous = self._state.get("version")
        if not self._state.get("first_seen"):
            if await self._async_send("first_seen", entries):
                await self._async_save(first_seen=True)
        elif previous and previous != version:
            await self._async_send("upgraded", entries, previous_version=previous)
        elif self._heartbeat_due():
            await self._async_send("heartbeat", entries)

    def _heartbeat_due(self) -> bool:
        assert self._state is not None
        last = dt_util.parse_datetime(str(self._state.get("last_ping", "")))
        if last is None:
            return True
        age = dt_util.utcnow() - last
        # A clock that was set back must not silence the census.
        return age >= MIN_HEARTBEAT_GAP or age < timedelta(0)

    async def _async_version(self) -> str:
        integration = await async_get_integration(self.hass, DOMAIN)
        return str(integration.version)

    async def _async_save(self, **changes: Any) -> None:
        assert self._state is not None
        self._state.update(changes)
        await self._store.async_save(self._state)

    async def _async_send(
        self, event: str, entries: list[ConfigEntry], **extra: str
    ) -> bool:
        """Post one message. A failure is only logged: the integration must not suffer."""
        assert self._state is not None
        version = await self._async_version()
        payload = {
            "schema_version": 3,
            "app": DOMAIN,
            "install_id": self._state["install_id"],
            "event": event,
            "app_version": version,
            "install_method": "source",
            "platform": platform.system() or "unknown",
            "architecture": platform.machine() or "unknown",
            "release_channel": "stable",
            "locale": _locale(self.hass.config.language),
            "dims": {
                "location_count_bucket": _bucket(max(1, len(entries))),
                "charger_count_bucket": self._charger_bucket(),
                "ha_version": ".".join(ha_version.split(".")[:2]),
                "features": _features(entries),
            },
            **extra,
        }
        try:
            async with async_get_clientsession(self.hass).post(
                f"{CENSUS_URL}/v1/ping", json=payload, timeout=TIMEOUT
            ) as response:
                response.raise_for_status()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Census %s not sent: %s", event, err)
            return False
        await self._async_save(last_ping=dt_util.utcnow().isoformat(), version=version)
        return True

    def _charger_bucket(self) -> str:
        """Coarse charger count, or unknown before the first data."""
        loaded = [v for v in self.hass.data.get(DOMAIN, {}).values() if isinstance(v, dict)]
        datas = [c.data for v in loaded if (c := v.get(DATA_COORDINATOR)) and c.data]
        if not datas:
            return "unknown"
        return _bucket(sum(len(data.chargers) for data in datas))

    def _start_timer(self) -> None:
        if self._unsub is None:
            self._unsub = async_track_time_interval(
                self.hass,
                self._async_tick,
                HEARTBEAT_INTERVAL,
                name=f"{DOMAIN} census",
                cancel_on_shutdown=True,
            )

    def _stop_timer(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    async def _async_tick(self, _now: datetime) -> None:
        await self.async_sync()


DATA_CENSUS: HassKey[Census] = HassKey(f"{DOMAIN}_census")


@callback
def async_schedule_census(hass: HomeAssistant, removed: str | None = None) -> None:
    """Sync in the background, so a slow receiver never delays Home Assistant."""
    if DATA_CENSUS not in hass.data:
        hass.data[DATA_CENSUS] = Census(hass)
    hass.async_create_background_task(
        hass.data[DATA_CENSUS].async_sync(removed), f"{DOMAIN} census"
    )
