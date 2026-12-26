"""Coordinator support for Danfoss Ally."""

from __future__ import annotations

from asyncio import Lock
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    STATE_OFF,
    STATE_ON,
    STATE_OPEN,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pydanfossally import DanfossAlly, exceptions

from .const import (
    CONF_EXTERNAL_SENSORS,
    CONF_WINDOW_SENSORS,
    CONF_WINDOW_SENSORS_PENDING_CLOSE,
    DOMAIN,
    SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)
PENDING_WRITE_TIMEOUT = 60.0
TIMEOUT_RETRY_AFTER = 60.0
CONNECTION_RETRY_AFTER = 120.0
FORBIDDEN_RETRY_AFTER = 1800.0
RATE_LIMIT_RETRY_AFTER = 900.0
SERVER_ERROR_RETRY_AFTER = 600.0
GENERIC_API_RETRY_AFTER = 300.0
RATE_LIMIT_ERROR_MESSAGE = "Danfoss Ally API rate limit reached (HTTP 429)."
AUTH_FAILED_MESSAGE = (
    "Authentication failed. Check your Consumer Key and Consumer Secret."
)
EXTERNAL_TEMP_REFRESH_INTERVAL = timedelta(minutes=30)
WINDOW_RESTORE_STORE_KEY = f"{DOMAIN}_window_restore"
WINDOW_RESTORE_STORE_VERSION = 1


class _CoordinatorLoggerAdapter(logging.LoggerAdapter):
    """Adjust coordinator log severity for expected runtime failures."""

    def __init__(
        self,
        logger: logging.Logger,
        coordinator: DanfossAllyDataUpdateCoordinator,
    ) -> None:
        """Initialize the adapter."""
        super().__init__(logger, extra={})
        self._coordinator = coordinator

    def error(self, msg: object, *args: object, **kwargs: object) -> None:
        """Downgrade runtime rate-limit refresh failures to warnings."""
        if self._should_warn_for_runtime_rate_limit(msg, args):
            self.warning(msg, *args, **kwargs)
            return

        super().error(msg, *args, **kwargs)

    def _should_warn_for_runtime_rate_limit(
        self,
        msg: object,
        args: tuple[object, ...],
    ) -> bool:
        """Return True when a runtime refresh rate-limit should be a warning."""
        if not getattr(self._coordinator, "_runtime_refresh_logging", False):
            return False

        if msg != "Error fetching %s data: %s" or len(args) < 2:
            return False

        return args[0] == DOMAIN and str(args[1]) == RATE_LIMIT_ERROR_MESSAGE


def _format_error(err: BaseException) -> str:
    """Return a useful error string even for exceptions without a message."""
    return str(err) or err.__class__.__name__


def _describe_api_error(err: BaseException) -> str:
    """Return a user-facing explanation for common API failures."""
    if isinstance(err, TimeoutError):
        return (
            "Danfoss Ally API timeout. Opening an issue will not help with this error."
        )
    if isinstance(err, ConnectionError):
        return "Could not reach the Danfoss Ally API."
    if isinstance(err, exceptions.ForbiddenError):
        return "Danfoss Ally API denied access (HTTP 403)."
    if isinstance(err, exceptions.RateLimitError):
        return RATE_LIMIT_ERROR_MESSAGE
    if isinstance(err, exceptions.InternalServerError):
        return "Danfoss Ally API server error (HTTP 5xx)."
    if isinstance(err, exceptions.BadRequestError):
        return "Danfoss Ally API rejected the request (HTTP 400)."
    if isinstance(err, exceptions.NotFoundError):
        return "Danfoss Ally API resource not found (HTTP 404)."
    if isinstance(err, exceptions.APIError):
        return f"Unexpected Danfoss Ally API error: {_format_error(err)}"
    return "Unexpected Danfoss Ally API error."


def _retry_after_for_error(err: BaseException) -> float:
    """Return the retry delay in seconds for common API failures."""
    if isinstance(err, TimeoutError):
        return TIMEOUT_RETRY_AFTER
    if isinstance(err, ConnectionError):
        return CONNECTION_RETRY_AFTER
    if isinstance(err, exceptions.ForbiddenError):
        return FORBIDDEN_RETRY_AFTER
    if isinstance(err, exceptions.RateLimitError):
        return RATE_LIMIT_RETRY_AFTER
    if isinstance(err, exceptions.InternalServerError):
        return SERVER_ERROR_RETRY_AFTER
    return GENERIC_API_RETRY_AFTER


@dataclass(slots=True)
class DanfossAllyRuntimeData:
    """Runtime data stored on a config entry."""

    client: DanfossAlly
    coordinator: DanfossAllyDataUpdateCoordinator


@dataclass(slots=True)
class PendingWrite:
    """Pending optimistic device updates awaiting confirmation from polling."""

    updates: dict[str, Any]
    expires_at: float
    baseline_response_time: int | None


@dataclass(slots=True)
class ExternalTempState:
    """Track external temperature state for a device."""

    entity_id: str
    last_sent_value: float | None  # in Celsius
    last_sent_at: float  # timestamp
    unsub_state_listener: Any | None = None
    unsub_refresh_timer: Callable[[], None] | None = None

    def cancel(self) -> None:
        """Remove the state listener and periodic refresh."""
        if self.unsub_state_listener:
            self.unsub_state_listener()
        if self.unsub_refresh_timer:
            self.unsub_refresh_timer()


@dataclass(slots=True)
class WindowRestoreState:
    """Thermostat settings saved by the former pause automation."""

    mode: str
    target_temperature: float | None


DanfossConfigEntry = ConfigEntry


class DanfossAllyDataUpdateCoordinator(
    DataUpdateCoordinator[dict[str, dict[str, Any]]]
):
    """Fetch and cache Danfoss Ally device data."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: DanfossAlly,
        entry: DanfossConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        self._pending_writes: dict[str, PendingWrite] = {}
        self._external_temp_states: dict[str, ExternalTempState] = {}
        self._window_lock = Lock()
        self._device_read_lock = Lock()
        self._window_sensor_unsub: Callable[[], None] | None = None
        self._window_startup_unsub: Callable[[], None] | None = None
        self._window_sync_active = False
        self._window_devices: dict[str, dict[str, Any]] = {}
        self._window_requested_states: dict[str, str] = {}
        self._window_restore_store = Store[dict[str, dict[str, str | float | None]]](
            hass,
            WINDOW_RESTORE_STORE_VERSION,
            WINDOW_RESTORE_STORE_KEY,
        )
        self._window_restore_states: dict[str, WindowRestoreState] = {}
        self._refresh_in_progress = False
        self._runtime_refresh_logging = False
        self.logger = _CoordinatorLoggerAdapter(_LOGGER, self)

    async def _async_refresh(
        self,
        log_failures: bool = True,
        raise_on_auth_failed: bool = False,
        scheduled: bool = False,
        raise_on_entry_error: bool = False,
    ) -> None:
        """Track whether refresh logging is happening during runtime."""
        self._runtime_refresh_logging = not raise_on_entry_error
        try:
            await super()._async_refresh(
                log_failures=log_failures,
                raise_on_auth_failed=raise_on_auth_failed,
                scheduled=scheduled,
                raise_on_entry_error=raise_on_entry_error,
            )
        finally:
            self._runtime_refresh_logging = False

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch the latest device list."""
        self._refresh_in_progress = True
        try:
            async with self._window_lock:
                self._window_requested_states.clear()
                try:
                    # Both list and status reads mutate the client's device cache.
                    async with self._device_read_lock:
                        devices = await self.client.get_devices()
                except exceptions.UnauthorizedError as err:
                    self._window_devices.clear()
                    raise ConfigEntryAuthFailed(AUTH_FAILED_MESSAGE) from err
                except (
                    TimeoutError,
                    ConnectionError,
                    exceptions.APIError,
                    exceptions.UnexpectedError,
                ) as err:
                    self._window_devices.clear()
                    raise UpdateFailed(
                        _describe_api_error(err),
                        retry_after=_retry_after_for_error(err),
                    ) from err

                self._window_devices = {
                    device_id: dict(device) for device_id, device in devices.items()
                }
                await self._async_sync_windows(from_poll=True)

                # Reconciliation can publish a status newer than the list.
                snapshot = {
                    device_id: self.data[device_id]
                    if self._is_stale_device(device_id, device)
                    else device
                    for device_id, device in devices.items()
                }
                return self._apply_pending_writes(snapshot)
        finally:
            self._refresh_in_progress = False

    async def async_request_refresh(self) -> None:
        """Request a refresh unless one is already in progress."""
        if getattr(self, "_refresh_in_progress", False):
            _LOGGER.debug(
                "Skipping refresh request because %s refresh is already in progress",
                DOMAIN,
            )
            return

        await super().async_request_refresh()

    async def async_set_mode(
        self,
        device_id: str,
        mode: str,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write a device mode and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_mode(device_id, mode),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set mode for {device_id}",
        )

    async def async_set_temperature(
        self,
        device_id: str,
        temperature: float,
        code: str = "manual_mode_fast",
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write a temperature setpoint and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_temperature(device_id, temperature, code),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set temperature for {device_id}",
        )

    async def async_set_temperature_for_mode(
        self,
        device_id: str,
        temperature: float,
        mode: str,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write a mode-aware temperature setpoint and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_temperature_for_mode(device_id, temperature, mode),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set temperature for {device_id}",
        )

    async def async_set_manual_temperature(
        self,
        device_id: str,
        temperature: float,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write a manual temperature override and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_manual_temperature(device_id, temperature),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set temperature for {device_id}",
        )

    async def async_set_external_temperature(
        self,
        device_id: str,
        temperature: float | None,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write an external sensor temperature and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_external_temperature(device_id, temperature),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set external temperature for {device_id}",
        )

    async def async_set_upper_temp(
        self,
        device_id: str,
        temperature: float,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write the upper temperature limit and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_upper_temp(device_id, temperature),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set upper temperature for {device_id}",
        )

    async def async_set_lower_temp(
        self,
        device_id: str,
        temperature: float,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write the lower temperature limit and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_lower_temp(device_id, temperature),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set lower temperature for {device_id}",
        )

    async def async_set_at_home_setting(
        self,
        device_id: str,
        temperature: float,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write the at-home setpoint and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_at_home_setting(device_id, temperature),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set at-home temperature for {device_id}",
        )

    async def async_set_leaving_home_setting(
        self,
        device_id: str,
        temperature: float,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write the leaving-home setpoint and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_leaving_home_setting(device_id, temperature),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set leaving-home temperature for {device_id}",
        )

    async def async_set_pause_setting(
        self,
        device_id: str,
        temperature: float,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write the pause setpoint and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_pause_setting(device_id, temperature),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set pause temperature for {device_id}",
        )

    async def async_set_holiday_setting(
        self,
        device_id: str,
        temperature: float,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write the holiday setpoint and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_holiday_setting(device_id, temperature),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set holiday temperature for {device_id}",
        )

    async def async_set_radiator_covered(
        self,
        device_id: str,
        covered: bool,
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Write the covered-radiator mode and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.set_radiator_covered(device_id, covered),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to set radiator covered for {device_id}",
        )

    async def async_send_commands(
        self,
        device_id: str,
        commands: list[tuple[str, Any]],
        *,
        optimistic_updates: dict[str, Any] | None = None,
    ) -> None:
        """Send generic commands and refresh state."""
        await self._async_run_write(
            device_id,
            self.client.send_command(device_id, commands),
            optimistic_updates=optimistic_updates,
            error_message=f"Failed to send command for {device_id}",
        )

    @property
    def external_sensors_config(self) -> dict[str, str]:
        """Return configured external sensor entity IDs by device ID."""
        if self.config_entry is None:
            return {}
        return self.config_entry.data.get(CONF_EXTERNAL_SENSORS, {})

    def get_external_sensor_entity_id(self, device_id: str) -> str | None:
        """Return configured external sensor entity ID for one device."""
        return self.external_sensors_config.get(device_id)

    @property
    def window_sensors_config(self) -> dict[str, str]:
        """Return configured window sensor entity IDs by device ID."""
        if self.config_entry is None:
            return {}
        return self.config_entry.data.get(CONF_WINDOW_SENSORS, {})

    def get_window_sensor_entity_id(self, device_id: str) -> str | None:
        """Return configured window sensor entity ID for one device."""
        return self.window_sensors_config.get(device_id)

    def get_temperature_entity_options(self) -> list[str]:
        """Return entity IDs that can provide a temperature value."""
        options: list[str] = []
        for state in self.hass.states.async_all():
            if not self._is_temperature_entity(state):
                continue
            if self._extract_temperature_celsius(state) is None:
                continue
            options.append(state.entity_id)

        options.sort()
        return options

    def get_window_entity_options(self) -> list[str]:
        """Return entity IDs that can provide an open/closed window state."""
        options: list[str] = []
        for state in self.hass.states.async_all():
            if not self._is_window_entity(state):
                continue
            options.append(state.entity_id)

        options.sort()
        return options

    async def async_set_external_sensor_entity(
        self,
        device_id: str,
        entity_id: str | None,
    ) -> None:
        """Persist the external sensor mapping and apply runtime listeners."""
        current_map = dict(self.external_sensors_config)

        if entity_id:
            current_map[device_id] = entity_id
        else:
            current_map.pop(device_id, None)

        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={
                **self.config_entry.data,
                CONF_EXTERNAL_SENSORS: current_map,
            },
        )

        if entity_id:
            await self.async_setup_external_temp_listeners()
            await self._async_handle_external_temp_change(device_id, entity_id)
            return

        await self.async_disable_external_temperature(device_id)

    async def async_set_window_sensor_entity(
        self,
        device_id: str,
        entity_id: str | None,
    ) -> None:
        """Persist the window sensor mapping and apply runtime listeners."""
        async with self._window_lock:
            current_map = dict(self.window_sensors_config)
            pending_close = self._window_pending_close

            if entity_id:
                current_map[device_id] = entity_id
                pending_close.discard(device_id)
            elif current_map.pop(device_id, None):
                pending_close.add(device_id)

            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={
                    **self.config_entry.data,
                    CONF_WINDOW_SENSORS: current_map,
                    CONF_WINDOW_SENSORS_PENDING_CLOSE: sorted(pending_close),
                },
            )
            if self._window_sync_active:
                self._async_track_window_sensors()
            self.async_update_listeners()
            await self._async_sync_windows(device_id)

    async def async_setup_external_temp_listeners(self) -> None:
        """Set up change listeners and periodic refreshes for external sensors."""
        from homeassistant.core import callback
        from homeassistant.helpers.event import (
            async_track_state_change_event,
            async_track_time_interval,
        )

        # Clear any existing listeners
        await self._async_unload_external_temp_listeners()

        external_sensors = self.external_sensors_config
        if not external_sensors:
            return

        _LOGGER.debug(
            "Setting up external temperature listeners for devices: %s",
            list(external_sensors.keys()),
        )

        for device_id, entity_id in external_sensors.items():
            if not entity_id:
                continue

            @callback
            def handle_state_change(
                event: Event[Any],
                device_id: str = device_id,
            ) -> None:
                """Handle external temperature entity state change."""
                new_state = event.data.get("new_state")
                if new_state is None or new_state.state == "unavailable":
                    return
                self.hass.async_create_task(
                    self._async_handle_external_temp_change(
                        device_id, event.data["entity_id"]
                    )
                )

            # Register state listener
            unsub = async_track_state_change_event(
                self.hass,
                [entity_id],
                handle_state_change,
            )

            # Store listener for cleanup
            runtime_state = ExternalTempState(
                entity_id=entity_id,
                last_sent_value=None,
                last_sent_at=0,
                unsub_state_listener=unsub,
            )
            self._external_temp_states[device_id] = runtime_state

            async def refresh_temperature(
                _now: datetime,
                device_id: str = device_id,
                runtime_state: ExternalTempState = runtime_state,
            ) -> None:
                """Refresh the active sensor even if its reading has not changed."""
                if self._external_temp_states.get(device_id) is runtime_state:
                    await self._async_handle_external_temp_change(
                        device_id, runtime_state.entity_id, refresh=True
                    )

            runtime_state.unsub_refresh_timer = async_track_time_interval(
                self.hass, refresh_temperature, EXTERNAL_TEMP_REFRESH_INTERVAL
            )
            _LOGGER.debug(
                "External temp listener subscribed for device %s to entity %s",
                device_id,
                entity_id,
            )
            self.hass.async_create_task(
                self._async_handle_external_temp_change(device_id, entity_id)
            )

    async def _async_unload_external_temp_listeners(self) -> None:
        """Cancel all external temperature listeners and refreshes."""
        for state in self._external_temp_states.values():
            state.cancel()
        self._external_temp_states.clear()

    async def async_disable_external_temperature(self, device_id: str) -> None:
        """Send -8000 to disable external temperature on the device and remove listener."""
        _LOGGER.debug("Disabling external temperature for device %s", device_id)

        # Remove the listener and refresh timer for this device only.
        state = self._external_temp_states.pop(device_id, None)
        if state:
            state.cancel()

        # Send -8000 to signal device to disable external temperature
        try:
            await self._async_run_write(
                device_id,
                self.client.send_command(device_id, [("ext_measured_rs", -8000)]),
                optimistic_updates=None,
                error_message=f"Failed to disable external temperature for {device_id}",
            )
            _LOGGER.debug("External temperature disabled on device %s", device_id)
        except HomeAssistantError as err:
            _LOGGER.warning("Failed to disable external temperature: %s", err)

    async def _async_handle_external_temp_change(
        self,
        device_id: str,
        entity_id: str,
        *,
        refresh: bool = False,
    ) -> None:
        """Send a valid sensor reading on change or periodic refresh."""
        try:
            current_state = self._external_temp_states.get(device_id)
            if current_state is None or current_state.entity_id != entity_id:
                return

            # Get the new state value from Home Assistant
            state = self.hass.states.get(entity_id)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                _LOGGER.debug(
                    "External temp entity %s is unavailable, not sending update",
                    entity_id,
                )
                return

            temp_celsius = self._extract_temperature_celsius(state)
            if temp_celsius is None:
                _LOGGER.warning(
                    "External temp entity %s has invalid state value: %s",
                    entity_id,
                    state.state,
                )
                return

            # Check if value has actually changed
            if not refresh and current_state.last_sent_value == temp_celsius:
                _LOGGER.debug(
                    "External temp for device %s unchanged (%.1f°C), skipping send",
                    device_id,
                    temp_celsius,
                )
                return

            # Send the temperature
            await self._async_send_external_temperature(device_id, temp_celsius)

        except Exception as err:  # pylint: disable=broad-except
            _LOGGER.exception("Error handling external temp change: %s", err)

    async def _async_send_external_temperature(
        self,
        device_id: str,
        temp_celsius: float,
    ) -> None:
        """Send external temperature to device via API."""
        # Convert to 0.01°C units (21.0°C → 2100)
        temp_value = int(round(temp_celsius * 100))

        _LOGGER.debug(
            "Sending external temperature %.1f°C (value: %d) to device %s",
            temp_celsius,
            temp_value,
            device_id,
        )

        runtime_state = self._external_temp_states.get(device_id)
        try:
            await self._async_execute_write(
                self.client.send_command(device_id, [("ext_measured_rs", temp_value)]),
                f"Failed to send external temperature to {device_id}",
            )
        except HomeAssistantError as err:
            _LOGGER.warning("Failed to send external temperature: %s", err)
            return

        if runtime_state and self._external_temp_states.get(device_id) is runtime_state:
            runtime_state.last_sent_value = temp_celsius
            runtime_state.last_sent_at = time.monotonic()

        await self._async_refresh_written_device(device_id)

    async def async_unload_external_temp_listeners(self) -> None:
        """Public method to unload listeners."""
        await self._async_unload_external_temp_listeners()

    @property
    def _window_pending_close(self) -> set[str]:
        """Return the devices that still need their former sensor input cleared."""
        return set(self.config_entry.data.get(CONF_WINDOW_SENSORS_PENDING_CLOSE, []))

    async def async_setup_window_sensor_listeners(self) -> None:
        """Track Home Assistant window sensors and reconcile their initial states."""
        async with self._window_lock:
            await self._async_load_window_restore_states()
            self._window_sync_active = True
            self._async_track_window_sensors()
            if self.hass.state != CoreState.running:
                self._window_startup_unsub = self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, self._async_handle_hass_started
                )
            await self._async_sync_windows()

    @callback
    def _async_track_window_sensors(self) -> None:
        """Refresh state subscriptions for the current sensor mapping."""
        if self._window_sensor_unsub:
            self._window_sensor_unsub()
            self._window_sensor_unsub = None
        sensor_ids = set(self.window_sensors_config.values())
        if sensor_ids:
            self._window_sensor_unsub = async_track_state_change_event(
                self.hass, sensor_ids, self._async_handle_window_sensor_change
            )

    async def _async_handle_hass_started(self, _event: Event) -> None:
        """Reconcile window states once Home Assistant has started."""
        self._window_startup_unsub = None
        async with self._window_lock:
            await self._async_sync_windows()

    async def _async_handle_window_sensor_change(self, event: Event) -> None:
        """Reconcile all thermostats using the changed sensor."""
        async with self._window_lock:
            for device_id, entity_id in self.window_sensors_config.items():
                if entity_id == event.data["entity_id"]:
                    await self._async_sync_windows(device_id)

    async def async_unload_window_sensor_listeners(self) -> None:
        """Stop synchronization and wait for any active window write."""
        self._window_sync_active = False
        async with self._window_lock:
            if self._window_sensor_unsub:
                self._window_sensor_unsub()
                self._window_sensor_unsub = None
            if self._window_startup_unsub:
                self._window_startup_unsub()
                self._window_startup_unsub = None

    async def _async_sync_windows(
        self, only_device: str | None = None, *, from_poll: bool = False
    ) -> None:
        """Reconcile the selected HA sensors with the thermostat external inputs."""
        if not self._window_sync_active or self.hass.state != CoreState.running:
            return

        sources = self.window_sensors_config
        pending_close = self._window_pending_close
        for device_id in (
            sources.keys() | pending_close | self._window_restore_states.keys()
        ):
            if not self._window_sync_active:
                break
            if only_device is not None and device_id != only_device:
                continue
            device = self._window_devices.get(device_id)
            if not device or not device.get("online", True):
                continue

            try:
                await self._async_restore_window_paused_device(device_id, device)
                pending_write = self._pending_writes.get(device_id)
                if not device.get("window_toggle") or (
                    pending_write
                    and pending_write.expires_at > time.monotonic()
                    and pending_write.updates.get("window_toggle") is False
                ):
                    continue

                reported = device.get("window_state_info")
                current = self._window_requested_states.get(device_id, reported)
                if device_id in pending_close:
                    if current != "close":
                        await self._async_write_window_state(device_id, "close")
                    if not from_poll or reported != "close":
                        continue

                    pending_close.remove(device_id)
                    self.hass.config_entries.async_update_entry(
                        self.config_entry,
                        data={
                            **self.config_entry.data,
                            CONF_WINDOW_SENSORS_PENDING_CLOSE: sorted(pending_close),
                        },
                    )
                elif source := sources.get(device_id):
                    state = self._extract_window_open_state(
                        self.hass.states.get(source)
                    )
                    if state is None or reported not in ("open", "close"):
                        continue
                    desired = "open" if state else "close"
                    if desired != current:
                        await self._async_write_window_state(device_id, desired)
            except HomeAssistantError:
                _LOGGER.warning(
                    "Unable to synchronize an Ally window input; will retry on the next poll"
                )

    async def async_set_window_detection(self, device_id: str, enabled: bool) -> None:
        """Update window detection without racing a native window input write."""
        async with self._window_lock:
            await self.async_send_commands(
                device_id,
                [("window_toggle", enabled)],
                optimistic_updates={"window_toggle": enabled},
            )
            if device := self._window_devices.get(device_id):
                device["window_toggle"] = enabled

    async def async_set_window_state(self, device_id: str, is_open: bool) -> None:
        """Send a manual external window command."""
        async with self._window_lock:
            if not (self.data or {}).get(device_id, {}).get("window_toggle"):
                raise HomeAssistantError(
                    "Window open state can only be set when window open detection is enabled."
                )
            await self._async_write_window_state(
                device_id, "open" if is_open else "close"
            )

    async def _async_write_window_state(self, device_id: str, value: str) -> None:
        """Write native window state and remember it until the next status poll."""
        await self.async_send_commands(device_id, [("window_state_info", value)])
        self._window_requested_states[device_id] = value

    async def _async_restore_window_paused_device(
        self, device_id: str, device: dict[str, Any]
    ) -> None:
        """Recover a thermostat left paused by the former window automation."""
        snapshot = self._window_restore_states.get(device_id)
        current_mode = device.get("mode")
        if snapshot is None or current_mode is None:
            return

        if current_mode == "pause":
            if snapshot.target_temperature is None:
                await self.async_set_mode(device_id, snapshot.mode)
            else:
                await self.async_set_temperature_for_mode(
                    device_id, snapshot.target_temperature, snapshot.mode
                )

        self._window_restore_states.pop(device_id)
        await self._async_save_window_restore_states()

    async def _async_load_window_restore_states(self) -> None:
        """Load persisted window restore state from Home Assistant storage."""
        stored = await self._window_restore_store.async_load()
        if not stored:
            self._window_restore_states = {}
            return

        self._window_restore_states = {
            device_id: WindowRestoreState(
                mode=str(snapshot["mode"]),
                target_temperature=(
                    float(snapshot["target_temperature"])
                    if snapshot.get("target_temperature") is not None
                    else None
                ),
            )
            for device_id, snapshot in stored.items()
            if isinstance(snapshot, dict) and isinstance(snapshot.get("mode"), str)
        }

    async def _async_save_window_restore_states(self) -> None:
        """Persist the current window restore state to Home Assistant storage."""
        await self._window_restore_store.async_save(
            {
                device_id: {
                    "mode": state.mode,
                    "target_temperature": state.target_temperature,
                }
                for device_id, state in self._window_restore_states.items()
            }
        )

    def _is_window_entity(self, state: Any) -> bool:
        """Return whether an entity should be offered as a window source."""
        if state is None:
            return False

        if state.domain == "group":
            return state.state in {STATE_ON, STATE_OFF}

        if state.domain != "binary_sensor":
            return False

        device_class = state.attributes.get("device_class")
        return device_class in {None, "window", "opening", "door", "garage_door"}

    def _extract_window_open_state(self, state: Any) -> bool | None:
        """Normalize a window sensor state to open/closed."""
        if state is None:
            return None

        if state.state in {STATE_UNKNOWN, STATE_UNAVAILABLE}:
            return None
        if state.state in {STATE_ON, STATE_OPEN}:
            return True
        if state.state == STATE_OFF:
            return False
        return None

    def _is_temperature_entity(self, state: Any) -> bool:
        """Return whether an entity should be offered as a temperature source."""
        if state.domain != "sensor":
            return False

        entity_id = getattr(state, "entity_id", "")
        if not entity_id or "." not in entity_id:
            return False

        domain = entity_id.split(".", 1)[0]
        device_class = state.attributes.get("device_class")
        unit = state.attributes.get("unit_of_measurement")

        if device_class == "temperature":
            return True

        if unit in {"°C", "°F", "K"}:
            return True

        return (
            domain == "climate"
            and state.attributes.get("current_temperature") is not None
        )

    def _extract_temperature_celsius(self, state: Any) -> float | None:
        """Extract a temperature value from a state object."""
        if state is None:
            return None

        try:
            return float(state.state)
        except (ValueError, TypeError):
            pass

        current_temperature = state.attributes.get("current_temperature")
        if current_temperature is None:
            return None

        try:
            return float(current_temperature)
        except (ValueError, TypeError):
            return None

    async def _async_run_write(
        self,
        device_id: str,
        request: Awaitable[bool],
        *,
        optimistic_updates: dict[str, Any] | None,
        error_message: str,
    ) -> None:
        """Execute a write request, apply optimistic state and refresh."""
        await self._async_execute_write(request, error_message)

        if optimistic_updates:
            self._register_pending_write(device_id, optimistic_updates)
            if self.data is not None:
                device = {**self.data.get(device_id, {}), **optimistic_updates}
                self._publish_device(device_id, device)

        await self._async_refresh_written_device(device_id)

    async def _async_execute_write(
        self, request: Awaitable[bool], error_message: str
    ) -> None:
        """Submit a command and report a rejected or failed write."""
        try:
            result = await request
        except exceptions.UnauthorizedError as err:
            raise ConfigEntryAuthFailed(AUTH_FAILED_MESSAGE) from err
        except (
            TimeoutError,
            ConnectionError,
            exceptions.APIError,
            exceptions.UnexpectedError,
        ) as err:
            raise HomeAssistantError(
                f"{error_message}: {_describe_api_error(err)}"
            ) from err

        if result is False:
            raise HomeAssistantError(error_message)

    async def _async_refresh_written_device(self, device_id: str) -> None:
        """Read back an accepted write without changing its outcome."""
        try:
            async with self._device_read_lock:
                status = await self.client.refresh_device_status(device_id)
        except exceptions.UnauthorizedError:
            # The command succeeded. Let the caller persist any restore settings.
            if self.config_entry is not None:
                self.config_entry.async_start_reauth(self.hass)
            return
        except (
            TimeoutError,
            ConnectionError,
            exceptions.APIError,
            exceptions.UnexpectedError,
        ) as err:
            _LOGGER.warning(
                "Command accepted but status refresh failed: %s",
                _describe_api_error(err),
            )
            return

        if status is None or self._is_stale_device(device_id, status):
            return

        updated = self._apply_pending_writes({device_id: status})
        self._publish_device(device_id, updated[device_id])

    def _publish_device(self, device_id: str, device: dict[str, Any]) -> None:
        """Notify listeners without resetting the device list polling timer."""
        if self.data is not None and device_id in self.data:
            self.data = {**self.data, device_id: device}
            self.async_update_listeners()

    def _register_pending_write(self, device_id: str, updates: dict[str, Any]) -> None:
        """Record optimistic updates until the polled state reflects them."""
        existing = self._pending_writes.get(device_id)
        combined_updates = {**(existing.updates if existing else {}), **updates}
        baseline_response_time = self._get_device_response_time(device_id)
        self._pending_writes[device_id] = PendingWrite(
            updates=combined_updates,
            expires_at=time.monotonic() + PENDING_WRITE_TIMEOUT,
            baseline_response_time=baseline_response_time,
        )

    def _apply_pending_writes(
        self,
        devices: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """Overlay pending writes on top of freshly polled device data."""
        if not self._pending_writes:
            return devices

        now = time.monotonic()
        merged_devices = {**devices}

        for device_id, pending_write in list(self._pending_writes.items()):
            if pending_write.expires_at <= now:
                self._pending_writes.pop(device_id, None)
                continue

            if device_id not in merged_devices:
                continue

            device = merged_devices[device_id]
            if not self._has_fresh_device_response(device, pending_write):
                merged_devices[device_id] = {**device, **pending_write.updates}
                continue

            unresolved_updates: dict[str, Any] = {}

            for key, expected_value in pending_write.updates.items():
                if self._values_match(device.get(key), expected_value):
                    continue

                unresolved_updates[key] = expected_value

            if not unresolved_updates:
                self._pending_writes.pop(device_id, None)
                continue

            merged_devices[device_id] = {**device, **unresolved_updates}
            self._pending_writes[device_id] = PendingWrite(
                updates=unresolved_updates,
                expires_at=pending_write.expires_at,
                baseline_response_time=pending_write.baseline_response_time,
            )

        return merged_devices

    def _values_match(self, actual: Any, expected: Any) -> bool:
        """Compare polled and optimistic values with tolerance for floats."""
        if (
            isinstance(actual, int | float)
            and isinstance(expected, int | float)
            and not isinstance(actual, bool)
            and not isinstance(expected, bool)
        ):
            return math.isclose(float(actual), float(expected), abs_tol=0.05)

        return actual == expected

    def _get_device_response_time(self, device_id: str) -> int | None:
        """Return the cached response timestamp for one device."""
        if self.data is None:
            return None

        return self._coerce_response_time(
            self.data.get(device_id, {}).get("last_response_time")
        )

    def _has_fresh_device_response(
        self,
        device: dict[str, Any],
        pending_write: PendingWrite,
    ) -> bool:
        """Return whether the latest poll is newer than the write baseline."""
        if pending_write.baseline_response_time is None:
            return True

        response_time = self._coerce_response_time(device.get("last_response_time"))
        if response_time is None:
            return False

        return response_time > pending_write.baseline_response_time

    def _coerce_response_time(self, value: Any) -> int | None:
        """Normalize API timestamps so they can be compared safely."""
        if isinstance(value, bool):
            return None

        if isinstance(value, int):
            return value

        if isinstance(value, float):
            return int(value)

        if isinstance(value, str):
            try:
                return int(value)
            except ValueError:
                return None

        return None

    def _is_stale_device(self, device_id: str, device: dict[str, Any]) -> bool:
        """Ignore responses no newer than the cached state for this device."""
        current = self._get_device_response_time(device_id)
        incoming = self._coerce_response_time(device.get("last_response_time"))
        return current is not None and incoming is not None and incoming <= current
