"""Regression tests for pending write handling in the coordinator."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, State
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from pydanfossally import exceptions
from custom_components.danfoss_ally.coordinator import (
    CONNECTION_RETRY_AFTER,
    RATE_LIMIT_ERROR_MESSAGE,
    DanfossAllyDataUpdateCoordinator,
    FORBIDDEN_RETRY_AFTER,
    GENERIC_API_RETRY_AFTER,
    PendingWrite,
    RATE_LIMIT_RETRY_AFTER,
    SERVER_ERROR_RETRY_AFTER,
    TIMEOUT_RETRY_AFTER,
    WindowRestoreState,
    _CoordinatorLoggerAdapter,
)
from custom_components.danfoss_ally.const import DOMAIN, SCAN_INTERVAL


def test_apply_pending_writes_overlays_stale_polled_values() -> None:
    """Pending writes should mask stale server values until they are observed."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator._pending_writes = {
        "device-1": PendingWrite(
            updates={"mode": "manual", "manual_mode_fast": 23.0},
            expires_at=time.monotonic() + 60,
            baseline_response_time=None,
        )
    }

    devices = {
        "device-1": {
            "mode": "at_home",
            "manual_mode_fast": 21.0,
            "temperature": 20.5,
        }
    }

    merged = coordinator._apply_pending_writes(devices)

    assert merged["device-1"]["mode"] == "manual"
    assert merged["device-1"]["manual_mode_fast"] == 23.0
    assert "device-1" in coordinator._pending_writes


def test_apply_pending_writes_clears_confirmed_values() -> None:
    """Pending writes should clear once polling reflects the expected values."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator._pending_writes = {
        "device-1": PendingWrite(
            updates={"mode": "manual", "manual_mode_fast": 23.0},
            expires_at=time.monotonic() + 60,
            baseline_response_time=None,
        )
    }

    devices = {
        "device-1": {
            "mode": "manual",
            "manual_mode_fast": 23.0,
            "temperature": 20.5,
        }
    }

    merged = coordinator._apply_pending_writes(devices)

    assert merged["device-1"]["mode"] == "manual"
    assert merged["device-1"]["manual_mode_fast"] == 23.0
    assert coordinator._pending_writes == {}


def test_apply_pending_writes_waits_for_new_response_timestamp() -> None:
    """Stale poll snapshots should not override pending values."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator._pending_writes = {
        "device-1": PendingWrite(
            updates={"mode": "manual", "manual_mode_fast": 23.0},
            expires_at=time.monotonic() + 60,
            baseline_response_time=100,
        )
    }

    devices = {
        "device-1": {
            "mode": "at_home",
            "manual_mode_fast": 21.0,
            "temperature": 20.5,
            "last_response_time": 100,
        }
    }

    merged = coordinator._apply_pending_writes(devices)

    assert merged["device-1"]["mode"] == "manual"
    assert merged["device-1"]["manual_mode_fast"] == 23.0
    assert merged["device-1"]["temperature"] == 20.5
    assert "device-1" in coordinator._pending_writes


def test_apply_pending_writes_uses_new_response_timestamp_for_confirmation() -> None:
    """A newer poll may clear pending values once it matches the write."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator._pending_writes = {
        "device-1": PendingWrite(
            updates={"mode": "manual", "manual_mode_fast": 23.0},
            expires_at=time.monotonic() + 60,
            baseline_response_time=100,
        )
    }

    devices = {
        "device-1": {
            "mode": "manual",
            "manual_mode_fast": 23.0,
            "temperature": 20.5,
            "last_response_time": 101,
        }
    }

    merged = coordinator._apply_pending_writes(devices)

    assert merged["device-1"]["mode"] == "manual"
    assert merged["device-1"]["manual_mode_fast"] == 23.0
    assert coordinator._pending_writes == {}


@pytest.fixture
def coordinator() -> DanfossAllyDataUpdateCoordinator:
    """Set up two cached devices and a mocked Ally client."""
    instance = object.__new__(DanfossAllyDataUpdateCoordinator)
    instance.client = AsyncMock()
    instance.data = {
        "a": {"mode": "manual", "last_response_time": 100},
        "b": {"mode": "pause", "last_response_time": 100},
    }
    instance._pending_writes = {}
    instance.async_update_listeners = Mock()
    return instance


@pytest.mark.asyncio
async def test_poll_only_fetches_device_list(coordinator) -> None:
    """Startup and scheduled polls each need one list request."""
    assert timedelta(minutes=8) == SCAN_INTERVAL
    coordinator.client.get_devices.return_value = coordinator.data
    coordinator.data = None
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.data["a"]["mode"] == "manual"
    assert coordinator.data is not coordinator.client.get_devices.return_value

    assert await coordinator._async_update_data() == coordinator.data
    assert coordinator.client.get_devices.await_count == 2
    coordinator.client.refresh_devices.assert_not_called()


@pytest.mark.asyncio
async def test_unchanged_list_keeps_cached_state(coordinator) -> None:
    """Ignore changed values with the same list timestamp."""
    coordinator.client.get_devices.return_value = {
        "a": {"mode": "pause", "last_response_time": 100},
        "b": {"mode": "manual", "last_response_time": 101},
    }
    devices = await coordinator._async_update_data()
    assert devices["a"]["mode"] == "manual"
    assert devices["b"]["mode"] == "manual"


@pytest.mark.asyncio
async def test_poll_during_write(coordinator) -> None:
    """An older list can still contain updates for the other device."""
    response = asyncio.get_running_loop().create_future()

    async def get_devices():
        return await response

    coordinator.client.get_devices.side_effect = get_devices
    poll = asyncio.create_task(coordinator._async_update_data())
    await asyncio.sleep(0)
    coordinator.client.refresh_device_status.return_value = {
        "mode": "pause",
        "last_response_time": 102,
        "battery": 90,
    }
    await coordinator.async_set_mode("a", "pause", optimistic_updates={"mode": "pause"})
    assert coordinator._pending_writes == {}
    response.set_result(
        {
            "a": {"mode": "manual", "last_response_time": 101},
            "b": {"mode": "manual", "last_response_time": 101},
        }
    )

    devices = await poll
    assert devices["a"]["battery"] == 90
    assert devices["b"]["mode"] == "manual"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side_effect", "expected_retry_after"),
    [
        (TimeoutError(), TIMEOUT_RETRY_AFTER),
        (ConnectionError(), CONNECTION_RETRY_AFTER),
        (exceptions.ForbiddenError(), FORBIDDEN_RETRY_AFTER),
        (exceptions.RateLimitError(), RATE_LIMIT_RETRY_AFTER),
        (exceptions.InternalServerError(), SERVER_ERROR_RETRY_AFTER),
        (exceptions.APIError("boom"), GENERIC_API_RETRY_AFTER),
        (exceptions.UnexpectedError(), GENERIC_API_RETRY_AFTER),
    ],
)
async def test_update_data_sets_retry_after_by_error_type(
    side_effect: BaseException,
    expected_retry_after: float,
) -> None:
    """Coordinator retries should back off differently by failure type."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator.client = AsyncMock()
    coordinator.client.get_devices.side_effect = side_effect
    coordinator.data = None
    coordinator._pending_writes = {}

    with pytest.raises(UpdateFailed) as err_info:
        await coordinator._async_update_data()

    assert err_info.value.retry_after == expected_retry_after


@pytest.mark.asyncio
async def test_write_refreshes_only_changed_device(coordinator) -> None:
    """Read back the device even for commands without optimistic updates."""
    other = coordinator.data["b"]
    coordinator.client.refresh_device_status.return_value = {
        "mode": "pause",
        "last_response_time": 101,
    }
    await coordinator.async_set_mode("a", "pause")

    coordinator.client.refresh_device_status.assert_awaited_once_with("a")
    coordinator.client.get_devices.assert_not_called()
    coordinator.client.refresh_devices.assert_not_called()
    assert coordinator.data["a"]["mode"] == "pause"
    assert coordinator.data["b"] is other
    coordinator.async_update_listeners.assert_called_once()


@pytest.mark.asyncio
async def test_rejected_write_skips_status(coordinator) -> None:
    """A rejected command leaves the previous state intact."""
    coordinator.client.set_mode.return_value = False
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_mode(
            "a", "pause", optimistic_updates={"mode": "pause"}
        )
    coordinator.client.refresh_device_status.assert_not_called()
    assert coordinator.data["a"]["mode"] == "manual"


@pytest.mark.asyncio
async def test_status_timeout_after_write(coordinator) -> None:
    """A failed read does not invalidate an accepted command."""
    coordinator.client.refresh_device_status.side_effect = TimeoutError()
    await coordinator.async_set_mode("a", "pause", optimistic_updates={"mode": "pause"})
    assert coordinator.data["a"]["mode"] == "pause"
    coordinator.client.get_devices.assert_not_called()


@pytest.mark.asyncio
async def test_async_set_pause_setting_uses_dedicated_client_helper() -> None:
    """Pause writes should call the specialized API helper."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    pause_call = object()
    coordinator.client = Mock()
    coordinator.client.set_pause_setting = Mock(return_value=pause_call)
    coordinator.client.set_temperature_for_mode = Mock()
    coordinator._async_run_write = AsyncMock()

    await coordinator.async_set_pause_setting(
        "device-1",
        11.5,
        optimistic_updates={"pause_setting": 11.5},
    )

    coordinator.client.set_pause_setting.assert_called_once_with("device-1", 11.5)
    coordinator.client.set_temperature_for_mode.assert_not_called()
    coordinator._async_run_write.assert_awaited_once_with(
        "device-1",
        pause_call,
        optimistic_updates={"pause_setting": 11.5},
        error_message="Failed to set pause temperature for device-1",
    )


@pytest.mark.asyncio
async def test_async_set_holiday_setting_uses_dedicated_client_helper() -> None:
    """Holiday writes should call the specialized API helper."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    holiday_call = object()
    coordinator.client = Mock()
    coordinator.client.set_holiday_setting = Mock(return_value=holiday_call)
    coordinator.client.set_temperature_for_mode = Mock()
    coordinator._async_run_write = AsyncMock()

    await coordinator.async_set_holiday_setting(
        "device-1",
        6.5,
        optimistic_updates={"holiday_setting": 6.5},
    )

    coordinator.client.set_holiday_setting.assert_called_once_with("device-1", 6.5)
    coordinator.client.set_temperature_for_mode.assert_not_called()
    coordinator._async_run_write.assert_awaited_once_with(
        "device-1",
        holiday_call,
        optimistic_updates={"holiday_setting": 6.5},
        error_message="Failed to set holiday temperature for device-1",
    )


@pytest.mark.asyncio
async def test_async_request_refresh_skips_when_refresh_is_active() -> None:
    """Manual refresh requests should be ignored while another refresh is running."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator._refresh_in_progress = True

    with patch.object(
        DataUpdateCoordinator,
        "async_request_refresh",
        new=AsyncMock(),
    ) as super_request_refresh:
        await coordinator.async_request_refresh()

    super_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_request_refresh_calls_super_when_idle() -> None:
    """Manual refresh requests should still work when no refresh is active."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator._refresh_in_progress = False

    with patch.object(
        DataUpdateCoordinator,
        "async_request_refresh",
        new=AsyncMock(),
    ) as super_request_refresh:
        await coordinator.async_request_refresh()

    super_request_refresh.assert_awaited_once()


def test_runtime_rate_limit_refresh_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Runtime HTTP 429 refresh failures should be warnings, not errors."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator._runtime_refresh_logging = True
    logger = _CoordinatorLoggerAdapter(logging.getLogger(__name__), coordinator)

    with caplog.at_level(logging.WARNING):
        logger.error(
            "Error fetching %s data: %s",
            DOMAIN,
            UpdateFailed(RATE_LIMIT_ERROR_MESSAGE),
        )

    assert (
        "Error fetching danfoss_ally data: Danfoss Ally API rate limit reached (HTTP 429)."
        in caplog.text
    )
    assert [record.levelno for record in caplog.records] == [logging.WARNING]


def test_startup_rate_limit_refresh_logs_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Startup HTTP 429 refresh failures should remain errors."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator._runtime_refresh_logging = False
    logger = _CoordinatorLoggerAdapter(logging.getLogger(__name__), coordinator)

    with caplog.at_level(logging.ERROR):
        logger.error(
            "Error fetching %s data: %s",
            DOMAIN,
            UpdateFailed(RATE_LIMIT_ERROR_MESSAGE),
        )

    assert (
        "Error fetching danfoss_ally data: Danfoss Ally API rate limit reached (HTTP 429)."
        in caplog.text
    )
    assert [record.levelno for record in caplog.records] == [logging.ERROR]


class FakeStates:
    """Minimal Home Assistant states registry for coordinator tests."""

    def __init__(self, states: dict[str, State]) -> None:
        self._states = states

    def get(self, entity_id: str) -> State | None:
        return self._states.get(entity_id)

    def async_all(self) -> list[State]:
        return list(self._states.values())


class FakeBus:
    """Minimal Home Assistant event bus for coordinator tests."""

    def __init__(self) -> None:
        self.listen_once_calls: list[tuple[str, object]] = []

    def async_listen_once(self, event_type: str, callback) -> Mock:
        self.listen_once_calls.append((event_type, callback))
        return Mock()


def make_window_coordinator(
    *,
    device: dict | None = None,
    state: State | None = None,
    hass_state: CoreState = CoreState.running,
) -> DanfossAllyDataUpdateCoordinator:
    """Create a small coordinator stub for window pause tests."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator.data = {
        "device-1": device or {"mode": "manual", "manual_mode_fast": 21.0}
    }
    coordinator._pending_writes = {}
    coordinator._external_temp_states = {}
    coordinator._window_sensor_states = {}
    coordinator._window_restore_states = {}
    coordinator._window_restore_loaded = True
    coordinator._window_restore_store = AsyncMock()
    coordinator.config_entry = SimpleNamespace(
        data={"window_sensors": {"device-1": "binary_sensor.window"}},
    )
    bus = FakeBus()
    coordinator.hass = SimpleNamespace(
        states=FakeStates(
            {"binary_sensor.window": state or State("binary_sensor.window", "on")}
        ),
        state=hass_state,
        bus=bus,
        config_entries=SimpleNamespace(async_update_entry=Mock()),
        async_create_task=lambda coro: coro,
    )
    return coordinator


@pytest.mark.asyncio
async def test_pause_device_for_open_window_stores_previous_state() -> None:
    """Open windows should switch the thermostat to pause and persist restore data."""
    coordinator = make_window_coordinator()
    coordinator.async_set_mode = AsyncMock()
    coordinator._async_save_window_restore_states = AsyncMock()

    await coordinator._async_pause_device_for_open_window("device-1")

    coordinator.async_set_mode.assert_awaited_once_with(
        "device-1",
        "pause",
        optimistic_updates={"mode": "pause"},
    )
    assert coordinator._window_restore_states == {
        "device-1": WindowRestoreState(mode="manual", target_temperature=21.0)
    }
    coordinator._async_save_window_restore_states.assert_awaited_once()


@pytest.mark.asyncio
async def test_window_pause_survives_unauthorized_status_read() -> None:
    """Keep the restore settings when only the status read requires reauth."""
    coordinator = make_window_coordinator()
    coordinator.client = AsyncMock()
    coordinator.client.set_mode.return_value = True
    coordinator.client.refresh_device_status.side_effect = [
        exceptions.UnauthorizedError(),
        {"mode": "manual", "manual_mode_fast": 21.0},
    ]
    coordinator.config_entry.async_start_reauth = Mock()
    coordinator.async_update_listeners = Mock()

    await coordinator._async_pause_device_for_open_window("device-1")

    coordinator.config_entry.async_start_reauth.assert_called_once_with(
        coordinator.hass
    )
    coordinator._window_restore_store.async_save.assert_awaited_once_with(
        {"device-1": {"mode": "manual", "target_temperature": 21.0}}
    )

    await coordinator._async_restore_window_paused_device("device-1")

    coordinator.client.set_temperature_for_mode.assert_awaited_once_with(
        "device-1", 21.0, "manual"
    )
    coordinator._window_restore_store.async_save.assert_awaited_with({})


@pytest.mark.asyncio
async def test_unauthorized_pause_does_not_save_restore_state() -> None:
    """An unauthorized command never paused the thermostat."""
    coordinator = make_window_coordinator()
    coordinator.client = AsyncMock()
    coordinator.client.set_mode.side_effect = exceptions.UnauthorizedError()

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_pause_device_for_open_window("device-1")

    coordinator.client.refresh_device_status.assert_not_called()
    coordinator._window_restore_store.async_save.assert_not_called()


@pytest.mark.asyncio
async def test_restore_window_paused_device_restores_previous_mode_and_temperature() -> (
    None
):
    """Closing the window should restore the saved thermostat state."""
    coordinator = make_window_coordinator(
        device={"mode": "pause", "pause_setting": 7.0, "manual_mode_fast": 21.0}
    )
    coordinator._window_restore_states = {
        "device-1": WindowRestoreState(mode="manual", target_temperature=21.0)
    }
    coordinator.async_set_temperature_for_mode = AsyncMock()
    coordinator.async_set_mode = AsyncMock()
    coordinator._async_save_window_restore_states = AsyncMock()

    await coordinator._async_restore_window_paused_device("device-1")

    coordinator.async_set_temperature_for_mode.assert_awaited_once_with(
        "device-1",
        21.0,
        "manual",
        optimistic_updates={"mode": "manual", "manual_mode_fast": 21.0},
    )
    coordinator.async_set_mode.assert_not_called()
    assert coordinator._window_restore_states == {}
    coordinator._async_save_window_restore_states.assert_awaited_once()


@pytest.mark.asyncio
async def test_restore_window_paused_device_discards_stale_snapshot_if_user_resumed() -> (
    None
):
    """Manual user changes should win over an old stored restore snapshot."""
    coordinator = make_window_coordinator(
        device={"mode": "manual", "manual_mode_fast": 20.0}
    )
    coordinator._window_restore_states = {
        "device-1": WindowRestoreState(mode="at_home", target_temperature=19.0)
    }
    coordinator.async_set_temperature_for_mode = AsyncMock()
    coordinator._async_save_window_restore_states = AsyncMock()

    await coordinator._async_restore_window_paused_device("device-1")

    coordinator.async_set_temperature_for_mode.assert_not_called()
    assert coordinator._window_restore_states == {}
    coordinator._async_save_window_restore_states.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_window_sensor_change_schedules_pause_for_current_open_state() -> (
    None
):
    """Current open sensor state should schedule a pause action."""
    coordinator = make_window_coordinator(state=State("binary_sensor.window", "on"))
    cancel_callback = Mock()
    coordinator._async_schedule_window_action = Mock(return_value=cancel_callback)

    await coordinator._async_handle_window_sensor_change(
        "device-1",
        "binary_sensor.window",
    )

    coordinator._async_schedule_window_action.assert_called_once_with(
        "device-1",
        "binary_sensor.window",
        True,
    )
    assert coordinator._window_sensor_states["device-1"].pending_open is True
    assert (
        coordinator._window_sensor_states["device-1"].pending_timer is cancel_callback
    )


@pytest.mark.asyncio
async def test_handle_window_sensor_change_schedules_restore_for_current_closed_state() -> (
    None
):
    """A closed sensor at startup should schedule restore when pause state exists."""
    coordinator = make_window_coordinator(state=State("binary_sensor.window", "off"))
    coordinator._window_restore_states = {
        "device-1": WindowRestoreState(mode="manual", target_temperature=21.0)
    }
    cancel_callback = Mock()
    coordinator._async_schedule_window_action = Mock(return_value=cancel_callback)

    await coordinator._async_handle_window_sensor_change(
        "device-1",
        "binary_sensor.window",
    )

    coordinator._async_schedule_window_action.assert_called_once_with(
        "device-1",
        "binary_sensor.window",
        False,
    )
    assert coordinator._window_sensor_states["device-1"].pending_open is False


@pytest.mark.asyncio
async def test_setup_window_sensor_listeners_waits_for_hass_started_event() -> None:
    """Initial window evaluation should wait until Home Assistant startup is complete."""
    coordinator = make_window_coordinator(hass_state=CoreState.starting)
    coordinator._async_load_window_restore_states = AsyncMock()
    coordinator._async_unload_window_sensor_listeners = AsyncMock()
    coordinator._async_handle_window_sensor_change = AsyncMock()

    with patch(
        "homeassistant.helpers.event.async_track_state_change_event",
        return_value=Mock(),
    ):
        await coordinator.async_setup_window_sensor_listeners()

    coordinator._async_handle_window_sensor_change.assert_not_called()
    assert coordinator.hass.bus.listen_once_calls
    event_type, _callback = coordinator.hass.bus.listen_once_calls[0]
    assert event_type == EVENT_HOMEASSISTANT_STARTED


@pytest.mark.asyncio
async def test_set_window_sensor_entity_updates_runtime_listeners_immediately() -> None:
    """Changing the window source should notify entities immediately."""
    coordinator = make_window_coordinator()
    coordinator.async_update_listeners = Mock()
    coordinator.async_setup_window_sensor_listeners = AsyncMock()
    coordinator._async_handle_window_sensor_change = AsyncMock()

    await coordinator.async_set_window_sensor_entity(
        "device-1",
        "binary_sensor.window",
    )

    coordinator.async_update_listeners.assert_called_once()
