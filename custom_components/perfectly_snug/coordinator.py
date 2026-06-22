"""Data update coordinator for Perfectly Snug."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import TopperClient
from .const import (
    BACKOFF_INTERVAL_MAX,
    CONF_ROOM_TEMP_ENTITY,
    POLL_SETTINGS,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# Max age (seconds) before a zone's data is considered stale and entities go
# unavailable instead of showing frozen values.
ZONE_STALE_TIMEOUT = 120  # 2 minutes (4 missed polls at 30s interval)


class PerfectlySnugCoordinator(DataUpdateCoordinator[dict[str, dict[int, int]]]):
    """Coordinator to poll both topper zones."""

    def __init__(
        self,
        hass: HomeAssistant,
        clients: dict[str, TopperClient],
        room_temp_entity: str | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Perfectly Snug",
            update_interval=timedelta(seconds=UPDATE_INTERVAL),
        )
        self.clients = clients
        self.room_temp_entity = room_temp_entity
        self.room_temp: float | None = None
        self._zone_last_success: dict[str, datetime] = {}
        self._zone_fail_count: dict[str, int] = {}
        self._pending_refresh: asyncio.TimerHandle | None = None

    def is_zone_available(self, zone: str) -> bool:
        """Return True if a zone's data is fresh enough to be considered available."""
        last = self._zone_last_success.get(zone)
        if last is None:
            return False
        age = (datetime.now(timezone.utc) - last).total_seconds()
        return age < ZONE_STALE_TIMEOUT

    async def _async_update_data(self) -> dict[str, dict[int, int]]:
        """Fetch data from both zones."""
        # Carry forward previous data so partial failures don't cause KeyError
        data: dict[str, dict[int, int]] = dict(self.data) if self.data else {}

        # Read external room temperature sensor if configured
        if self.room_temp_entity:
            state = self.hass.states.get(self.room_temp_entity)
            if state and state.state not in ("unknown", "unavailable"):
                try:
                    self.room_temp = float(state.state)
                except (ValueError, TypeError):
                    self.room_temp = None
            else:
                self.room_temp = None

        async def fetch_zone(zone: str, client: TopperClient) -> None:
            try:
                settings = await client.async_get_settings(POLL_SETTINGS)
                data[zone] = settings
                self._zone_last_success[zone] = datetime.now(timezone.utc)
                if self._zone_fail_count.get(zone, 0) > 0:
                    _LOGGER.info(
                        "Zone %s recovered after %d consecutive failures",
                        zone, self._zone_fail_count[zone],
                    )
                self._zone_fail_count[zone] = 0
            except ConnectionError as err:
                self._zone_fail_count.setdefault(zone, 0)
                self._zone_fail_count[zone] += 1
                backoff = self._current_backoff()
                _LOGGER.warning(
                    "Failed to update %s zone (failure #%d, next poll in %ds): %s",
                    zone, self._zone_fail_count[zone], backoff, err,
                )

        tasks = [fetch_zone(z, c) for z, c in self.clients.items()]
        await asyncio.gather(*tasks)

        if not data:
            raise UpdateFailed("Could not reach any topper zone")

        self._schedule_backoff_update()
        return data

    async def async_set_setting(
        self, zone: str, setting_id: int, value: int
    ) -> bool:
        """Set a setting on a specific zone."""
        client = self.clients.get(zone)
        if not client:
            return False
        try:
            await client.async_set_setting(setting_id, value)
        except ConnectionError:
            return False
        self._schedule_delayed_refresh()
        return True

    async def async_set_settings(
        self, zone: str, settings: dict[int, int]
    ) -> bool:
        """Set multiple settings on a specific zone."""
        client = self.clients.get(zone)
        if not client:
            return False
        try:
            await client.async_set_settings(settings)
        except ConnectionError:
            return False
        self._schedule_delayed_refresh()
        return True

    def _schedule_delayed_refresh(self):
        """Schedule a single delayed refresh, cancelling any prior pending one."""
        if self._pending_refresh is not None:
            self._pending_refresh.cancel()
        self._pending_refresh = self.hass.loop.call_later(
            2.0, lambda: self.hass.async_create_task(self.async_request_refresh())
        )

    def cancel_pending_refreshes(self):
        """Cancel any pending delayed refresh timer."""
        if self._pending_refresh is not None:
            self._pending_refresh.cancel()
            self._pending_refresh = None

    def _current_backoff(self) -> int:
        """Calculate the poll interval with exponential backoff based on failures."""
        max_failures = max(self._zone_fail_count.values(), default=0)
        if max_failures == 0:
            return UPDATE_INTERVAL
        backoff = UPDATE_INTERVAL * (2 ** (max_failures - 1))
        return min(backoff, BACKOFF_INTERVAL_MAX)

    def _schedule_backoff_update(self):
        """Adjust the update interval using exponential backoff."""
        backoff = self._current_backoff()
        new_interval = timedelta(seconds=backoff)
        if self.update_interval != new_interval:
            self.update_interval = new_interval
            _LOGGER.debug(
                "Poll interval set to %ds (max failures: %d)",
                backoff, max(self._zone_fail_count.values(), default=0),
            )
