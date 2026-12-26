"""Install census: what is sent, and when nothing may be sent."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from ha_smappee_overview import census
from ha_smappee_overview.const import (
    CONF_DEMO_MODE,
    CONF_ENABLE_CENSUS,
    DATA_COORDINATOR,
    DOMAIN,
)


class FakeHome:
    """Home Assistant, its storage file and the receiver, as far as the census sees them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.file: dict[str, Any] | None = None
        self.sent: list[dict[str, Any]] = []
        self.down = False
        self.version = "1.0.0"
        self.now = datetime(2026, 12, 1, tzinfo=UTC)
        self.entries: list[Any] = []
        data = SimpleNamespace(chargers=[SimpleNamespace(serial="SERIAL-4711")] * 2)
        self.hass = SimpleNamespace(
            data={DOMAIN: {"e1": {DATA_COORDINATOR: SimpleNamespace(data=data)}}},
            config=SimpleNamespace(language="nl"),
            config_entries=SimpleNamespace(async_entries=lambda _d, **_k: list(self.entries)),
        )
        home = self

        class Store:
            def __init__(self, *_args: Any) -> None:
                pass

            def __class_getitem__(cls, _item: Any) -> type:
                return cls

            async def async_load(self) -> dict[str, Any] | None:
                return dict(home.file) if home.file else None

            async def async_save(self, state: dict[str, Any]) -> None:
                home.file = dict(state)

        class Response:
            async def __aenter__(self) -> Response:
                if home.down:
                    raise aiohttp.ClientError
                return self

            async def __aexit__(self, *_args: Any) -> None:
                return None

            def raise_for_status(self) -> None:
                return None

        def post(_url: str, *, json: dict[str, Any], **_kwargs: Any) -> Response:
            if not home.down:
                home.sent.append(json)
            return Response()

        async def integration(*_args: Any) -> Any:
            return SimpleNamespace(version=home.version)

        monkeypatch.setattr(census, "Store", Store)
        monkeypatch.setattr(census, "async_get_integration", integration)
        monkeypatch.setattr(census, "async_track_time_interval", lambda *_a, **_k: lambda: None)
        monkeypatch.setattr(
            census, "async_get_clientsession", lambda _hass: SimpleNamespace(post=post)
        )
        monkeypatch.setattr(census.dt_util, "utcnow", lambda: home.now)

    def add(self, entry_id: str, **options: Any) -> Any:
        entry = SimpleNamespace(
            entry_id=entry_id, options=options, data={"username": "user-4711@example.com"}
        )
        self.entries.append(entry)
        return entry

    def restart(self, removed: str | None = None) -> None:
        """A new client reading the stored state, like a restart or reload."""
        asyncio.run(census.Census(self.hass).async_sync(removed))

    @property
    def events(self) -> list[str]:
        return [ping["event"] for ping in self.sent]


@pytest.fixture
def home(monkeypatch: pytest.MonkeyPatch) -> FakeHome:
    return FakeHome(monkeypatch)


def test_payload(home: FakeHome) -> None:
    home.add("e1", **{CONF_ENABLE_CENSUS: True, CONF_DEMO_MODE: True})
    home.restart()
    (ping,) = home.sent
    assert ping["app"] == DOMAIN
    assert ping["event"] == "first_seen"
    assert uuid.UUID(ping["install_id"]).version == 4
    assert ping["dims"]["location_count_bucket"] == "1"
    assert ping["dims"]["charger_count_bucket"] == "2-5"
    assert ping["dims"]["features"] == ["demo_mode"]
    assert "4711" not in json.dumps(ping)


def test_one_ping_a_day_and_one_upgrade(home: FakeHome) -> None:
    home.add("e1", **{CONF_ENABLE_CENSUS: True})
    for _ in range(3):
        home.restart()
    home.now += timedelta(hours=21)
    home.restart()
    home.version = "1.1.0"
    home.restart()
    home.restart()
    assert home.events == ["first_seen", "heartbeat", "upgraded"]
    assert home.sent[-1]["previous_version"] == "1.0.0"
    assert len({ping["install_id"] for ping in home.sent}) == 1


def test_goodbye_once_when_turned_off(home: FakeHome) -> None:
    entry = home.add("e1", **{CONF_ENABLE_CENSUS: True})
    home.restart()
    entry.options = {CONF_ENABLE_CENSUS: False}
    home.restart()
    home.restart()
    assert home.events == ["first_seen", "goodbye"]
    entry.options = {CONF_ENABLE_CENSUS: True}
    home.restart()
    assert home.events[-1] == "heartbeat"


def test_goodbye_when_the_last_sharing_entry_is_removed(home: FakeHome) -> None:
    home.add("e1", **{CONF_ENABLE_CENSUS: True})
    home.add("e2", **{CONF_ENABLE_CENSUS: True})
    home.restart()
    home.restart(removed="e1")
    assert home.events == ["first_seen"]
    home.entries.pop(0)
    home.restart(removed="e2")
    assert home.events == ["first_seen", "goodbye"]


def test_entry_from_before_the_census_sends_nothing(home: FakeHome) -> None:
    home.add("e1")
    home.restart()
    home.restart(removed="e1")
    assert home.events == []


def test_unreachable_receiver_is_retried(home: FakeHome) -> None:
    home.add("e1", **{CONF_ENABLE_CENSUS: True})
    home.down = True
    home.restart()
    home.down = False
    home.restart()
    assert home.events == ["first_seen"]
