"""Regression tests for pending write handling in the coordinator."""

from __future__ import annotations

from asyncio import Event as AsyncEvent, Lock, create_task, sleep
import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, Event, State
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from pydanfossally import DanfossAlly, exceptions
from custom_components.danfoss_ally.coordinator import (
    CONNECTION_RETRY_AFTER,
    RATE_LIMIT_ERROR_MESSAGE,
    DanfossAllyDataUpdateCoordinator,
    ExternalTempState,
    FORBIDDEN_RETRY_AFTER,
    GENERIC_API_RETRY_AFTER,
    PendingWrite,
    RATE_LIMIT_RETRY_AFTER,
    SERVER_ERROR_RETRY_AFTER,
    TIMEOUT_RETRY_AFTER,
    WindowRestoreState,
    _CoordinatorLoggerAdapter,
)
from custom_components.danfoss_ally.const import (
    CONF_WINDOW_SENSORS,
    CONF_WINDOW_SENSORS_PENDING_CLOSE,
    DOMAIN,
    SCAN_INTERVAL,
)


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
    instance._window_lock = Lock()
    instance._device_read_lock = Lock()
    instance._window_devices = {}
    instance._window_requested_states = {}
    instance._window_sync_active = False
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
async def test_poll_after_write_keeps_newer_status(coordinator) -> None:
    """An older list can still contain updates for the other device."""
    coordinator.client.refresh_device_status.return_value = {
        "mode": "pause",
        "last_response_time": 102,
        "battery": 90,
    }
    await coordinator.async_set_mode("a", "pause", optimistic_updates={"mode": "pause"})
    assert coordinator._pending_writes == {}
    coordinator.client.get_devices.return_value = {
        "a": {"mode": "manual", "last_response_time": 101},
        "b": {"mode": "manual", "last_response_time": 101},
    }

    devices = await coordinator._async_update_data()

    assert devices["a"]["battery"] == 90
    assert devices["b"]["mode"] == "manual"


@pytest.mark.asyncio
async def test_poll_removing_device_waits_for_status_read(coordinator) -> None:
    """A poll cannot clear client metadata while a status read uses it."""
    status_started = AsyncEvent()
    release_status = AsyncEvent()

    async def get_device_status(device_id):
        status_started.set()
        await release_status.wait()
        return {"result": [{"code": "mode", "value": "pause"}], "t": 102}

    api = Mock(
        get_devices=AsyncMock(
            side_effect=[
                {"result": [{"id": "a", "status": []}], "t": 100},
                {"result": [], "t": 103},
            ]
        ),
        set_mode=AsyncMock(return_value=True),
        get_device_status=AsyncMock(side_effect=get_device_status),
        get_diagnostics=Mock(return_value={"request_counts": {}}),
    )
    coordinator.client = DanfossAlly(api=api)
    coordinator.data = await coordinator._async_update_data()

    write = create_task(
        coordinator.async_set_mode("a", "pause", optimistic_updates={"mode": "pause"})
    )
    await status_started.wait()
    poll = create_task(coordinator._async_update_data())
    await sleep(0)
    list_calls_while_waiting = api.get_devices.await_count
    release_status.set()

    await write
    assert await poll == {}
    assert list_calls_while_waiting == 1
    assert api.get_devices.await_count == 2


@pytest.mark.asyncio
async def test_external_temperature_tracking_updates_before_status_read(coordinator):
    """Late status reads cannot overwrite the last accepted temperature."""
    status_started = AsyncEvent()
    release_status = AsyncEvent()
    sensor = ExternalTempState("sensor.room_temperature", None, 0)
    coordinator._external_temp_states = {"a": sensor}

    async def get_device_status(device_id):
        status_started.set()
        await release_status.wait()
        return None

    coordinator.client.send_command.return_value = True
    coordinator.client.refresh_device_status.side_effect = get_device_status
    first = create_task(coordinator._async_send_external_temperature("a", 20))
    await status_started.wait()
    assert sensor.last_sent_value == 20
    second = create_task(coordinator._async_send_external_temperature("a", 21))
    await sleep(0)
    value_while_waiting = sensor.last_sent_value
    release_status.set()
    await first
    await second

    assert value_while_waiting == 21
    assert sensor.last_sent_value == 21
    coordinator.client.send_command.assert_awaited_with(
        "a", [("ext_measured_rs", 2100)]
    )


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
    coordinator._window_lock = Lock()
    coordinator._device_read_lock = Lock()
    coordinator._window_devices = {}
    coordinator._window_requested_states = {}
    coordinator._window_sync_active = False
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


@pytest.fixture
def window_coordinator() -> DanfossAllyDataUpdateCoordinator:
    """Create a coordinator with mocked Home Assistant storage and cloud commands."""
    coordinator = object.__new__(DanfossAllyDataUpdateCoordinator)
    coordinator.data = {
        "device-1": {
            "online": True,
            "window_toggle": True,
            "window_state_info": "close",
            "window_open": True,
            "mode": "manual",
            "manual_mode_fast": 21.0,
        }
    }
    coordinator._window_devices = {"device-1": coordinator.data["device-1"].copy()}
    coordinator._window_requested_states = {}
    coordinator._window_lock = Lock()
    coordinator._device_read_lock = Lock()
    coordinator._window_sync_active = True
    coordinator._window_sensor_unsub = None
    coordinator._window_startup_unsub = None
    coordinator._window_restore_states = {}
    coordinator._pending_writes = {}
    coordinator._window_restore_store = AsyncMock()
    coordinator._window_restore_store.async_load.return_value = None
    coordinator.config_entry = SimpleNamespace(
        data={CONF_WINDOW_SENSORS: {"device-1": "binary_sensor.window"}},
    )

    def update_entry(entry, *, data):
        entry.data = data

    coordinator.hass = SimpleNamespace(
        states=FakeStates(
            {"binary_sensor.window": State("binary_sensor.window", "on")}
        ),
        state=CoreState.running,
        bus=FakeBus(),
        config_entries=SimpleNamespace(
            async_update_entry=Mock(side_effect=update_entry)
        ),
    )
    coordinator.client = AsyncMock()
    coordinator.client.refresh_device_status.return_value = None
    coordinator.async_update_listeners = Mock()
    return coordinator


def window_event() -> Event:
    """Create a change event for the configured sensor."""
    return Event("state_changed", {"entity_id": "binary_sensor.window"})


@pytest.mark.asyncio
async def test_window_sensor_writes_open_and_close_without_changing_mode(
    window_coordinator,
):
    """Use the external input even if the thermostat reports overall window open."""
    await window_coordinator._async_handle_window_sensor_change(window_event())
    await window_coordinator._async_handle_window_sensor_change(window_event())
    window_coordinator.client.send_command.assert_awaited_once_with(
        "device-1", [("window_state_info", "open")]
    )

    window_coordinator.hass.states._states["binary_sensor.window"] = State(
        "binary_sensor.window", "off"
    )
    await window_coordinator._async_handle_window_sensor_change(window_event())

    window_coordinator.client.send_command.assert_awaited_with(
        "device-1", [("window_state_info", "close")]
    )
    assert window_coordinator.data["device-1"]["mode"] == "manual"
    window_coordinator.client.set_mode.assert_not_awaited()
    window_coordinator.client.set_temperature_for_mode.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("sensor_state", ["unknown", "unavailable", "off"])
async def test_window_sync_skips_unavailable_or_matching_sensor(
    window_coordinator, sensor_state
):
    """Only a known state that differs from the external input causes a write."""
    window_coordinator.hass.states._states["binary_sensor.window"] = State(
        "binary_sensor.window", sensor_state
    )
    await window_coordinator._async_handle_window_sensor_change(window_event())
    window_coordinator.client.send_command.assert_not_awaited()


@pytest.mark.asyncio
async def test_window_poll_reconciles_after_reconnect_and_detection_enabled(
    window_coordinator,
):
    """Poll using the external state from the new API response."""
    client = window_coordinator.client
    client.get_devices.side_effect = [
        {
            "device-1": {
                "online": False,
                "window_toggle": True,
                "window_state_info": "close",
            }
        },
        {
            "device-1": {
                "online": True,
                "window_toggle": False,
                "window_state_info": "close",
            }
        },
        {"device-1": {"online": True, "window_toggle": True}},
        {
            "device-1": {
                "online": True,
                "window_toggle": True,
                "window_state_info": "close",
            }
        },
        {
            "device-1": {
                "online": True,
                "window_toggle": True,
                "window_state_info": "open",
            }
        },
    ]
    for _ in range(3):
        await window_coordinator._async_update_data()
    client.send_command.assert_not_awaited()

    await window_coordinator._async_update_data()
    await window_coordinator._async_update_data()
    client.send_command.assert_awaited_once_with(
        "device-1", [("window_state_info", "open")]
    )
    assert (
        window_coordinator.get_window_sensor_entity_id("device-1")
        == "binary_sensor.window"
    )


@pytest.mark.asyncio
async def test_window_poll_keeps_status_read_after_native_write(window_coordinator):
    """The list cannot overwrite newer status read during window reconciliation."""
    client = window_coordinator.client
    client.get_devices.return_value = {
        "device-1": {
            **window_coordinator.data["device-1"],
            "last_response_time": 101,
        }
    }
    client.refresh_device_status.return_value = {
        **client.get_devices.return_value["device-1"],
        "window_state_info": "open",
        "last_response_time": 102,
    }

    devices = await window_coordinator._async_update_data()

    client.send_command.assert_awaited_once_with(
        "device-1", [("window_state_info", "open")]
    )
    client.refresh_device_status.assert_awaited_once_with("device-1")
    assert devices["device-1"]["window_state_info"] == "open"
    assert devices["device-1"]["last_response_time"] == 102


@pytest.mark.asyncio
async def test_removing_window_sensor_persists_close_until_reported_closed(
    window_coordinator,
):
    """Keep cleanup pending while detection is off or the API rejects the write."""
    client = window_coordinator.client
    window_coordinator._window_devices["device-1"]["window_toggle"] = False
    await window_coordinator.async_set_window_sensor_entity("device-1", None)
    assert window_coordinator.config_entry.data[CONF_WINDOW_SENSORS] == {}
    assert window_coordinator.config_entry.data[CONF_WINDOW_SENSORS_PENDING_CLOSE] == [
        "device-1"
    ]
    client.send_command.assert_not_awaited()

    client.get_devices.return_value = {
        "device-1": {
            "online": True,
            "window_toggle": True,
            "window_state_info": "open",
        },
    }
    client.send_command.side_effect = [False, True]
    await window_coordinator._async_update_data()
    assert window_coordinator.config_entry.data[CONF_WINDOW_SENSORS_PENDING_CLOSE] == [
        "device-1"
    ]
    await window_coordinator._async_update_data()
    assert window_coordinator.config_entry.data[CONF_WINDOW_SENSORS_PENDING_CLOSE] == [
        "device-1"
    ]
    client.get_devices.return_value["device-1"]["window_state_info"] = "close"
    await window_coordinator._async_update_data()
    await window_coordinator._async_update_data()

    assert window_coordinator.config_entry.data[CONF_WINDOW_SENSORS_PENDING_CLOSE] == []
    assert client.send_command.await_count == 2
    client.send_command.assert_awaited_with(
        "device-1", [("window_state_info", "close")]
    )


@pytest.mark.asyncio
async def test_removing_window_sensor_after_close_write_waits_for_poll(
    window_coordinator,
):
    """Keep cleanup pending when a close command was accepted but not applied."""
    client = window_coordinator.client
    status = window_coordinator.data["device-1"].copy()
    status["window_state_info"] = "open"
    client.get_devices.return_value = {"device-1": status}
    await window_coordinator._async_update_data()

    window_coordinator.hass.states._states["binary_sensor.window"] = State(
        "binary_sensor.window", "off"
    )
    await window_coordinator._async_handle_window_sensor_change(window_event())
    await window_coordinator.async_set_window_sensor_entity("device-1", None)
    assert window_coordinator._window_pending_close == {"device-1"}
    client.send_command.assert_awaited_once_with(
        "device-1", [("window_state_info", "close")]
    )

    await window_coordinator._async_update_data()
    assert window_coordinator._window_pending_close == {"device-1"}
    assert client.send_command.await_count == 2
    client.send_command.assert_awaited_with(
        "device-1", [("window_state_info", "close")]
    )

    status["window_state_info"] = "close"
    await window_coordinator._async_update_data()
    assert not window_coordinator._window_pending_close
    assert client.send_command.await_count == 2


@pytest.mark.asyncio
async def test_window_sensor_change_during_poll_write_uses_latest_sensor_state(
    window_coordinator,
):
    """Serialize event and poll writes so a pending open cannot overwrite close."""
    write_started = AsyncEvent()
    release_write = AsyncEvent()

    async def send_command(device_id, commands):
        if commands == [("window_state_info", "open")]:
            write_started.set()
            await release_write.wait()
        return True

    client = window_coordinator.client
    client.get_devices.return_value = window_coordinator.data
    client.send_command.side_effect = send_command
    refresh = create_task(window_coordinator._async_update_data())
    await write_started.wait()
    window_coordinator.hass.states._states["binary_sensor.window"] = State(
        "binary_sensor.window", "off"
    )
    event = create_task(
        window_coordinator._async_handle_window_sensor_change(window_event())
    )
    release_write.set()
    await refresh
    await event

    assert client.send_command.await_count == 2
    client.send_command.assert_awaited_with(
        "device-1", [("window_state_info", "close")]
    )


@pytest.mark.asyncio
async def test_window_sensor_waits_for_home_assistant_startup(window_coordinator):
    """Apply the initial sensor value after Home Assistant startup."""
    window_coordinator.hass.state = CoreState.starting
    with patch(
        "custom_components.danfoss_ally.coordinator.async_track_state_change_event",
        return_value=Mock(),
    ):
        await window_coordinator.async_setup_window_sensor_listeners()

    window_coordinator.client.send_command.assert_not_awaited()
    event_type, callback = window_coordinator.hass.bus.listen_once_calls[0]
    assert event_type == EVENT_HOMEASSISTANT_STARTED
    window_coordinator.hass.state = CoreState.running
    await callback(Event(event_type))
    window_coordinator.client.send_command.assert_awaited_once_with(
        "device-1", [("window_state_info", "open")]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["pause", "manual"])
async def test_upgrade_restores_only_a_legacy_pause(window_coordinator, mode):
    """Recover a legacy pause once, preserving user changes made since the pause."""
    window_coordinator._window_devices["device-1"]["mode"] = mode
    window_coordinator._window_restore_states = {
        "device-1": WindowRestoreState(mode="at_home", target_temperature=19.0),
    }
    await window_coordinator._async_handle_window_sensor_change(window_event())
    await window_coordinator._async_handle_window_sensor_change(window_event())

    if mode == "pause":
        window_coordinator.client.set_temperature_for_mode.assert_awaited_once_with(
            "device-1", 19.0, "at_home"
        )
    else:
        window_coordinator.client.set_temperature_for_mode.assert_not_awaited()
    window_coordinator._window_restore_store.async_save.assert_awaited_once_with({})


@pytest.mark.asyncio
async def test_native_window_write_survives_unauthorized_status_read(
    window_coordinator,
) -> None:
    """Keep the accepted native input and request reauthentication."""
    window_coordinator.config_entry.async_start_reauth = Mock()
    window_coordinator.client.send_command.return_value = True
    window_coordinator.client.refresh_device_status.side_effect = (
        exceptions.UnauthorizedError()
    )

    await window_coordinator._async_handle_window_sensor_change(window_event())
    await window_coordinator._async_handle_window_sensor_change(window_event())

    window_coordinator.config_entry.async_start_reauth.assert_called_once_with(
        window_coordinator.hass
    )
    window_coordinator.client.send_command.assert_awaited_once_with(
        "device-1", [("window_state_info", "open")]
    )
    assert window_coordinator._window_requested_states == {"device-1": "open"}
    assert (
        window_coordinator._window_devices["device-1"]["window_state_info"] == "close"
    )


@pytest.mark.asyncio
async def test_unauthorized_window_command_skips_status_read(window_coordinator):
    """A rejected native input must not be recorded as accepted."""
    window_coordinator.client.send_command.side_effect = exceptions.UnauthorizedError()

    with pytest.raises(ConfigEntryAuthFailed):
        await window_coordinator.async_set_window_state("device-1", True)

    window_coordinator.client.refresh_device_status.assert_not_called()
    assert (
        window_coordinator._window_devices["device-1"]["window_state_info"] == "close"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_manual_window_command_respects_detection_switch(
    window_coordinator, enabled
):
    """Keep the manual action functional while serializing its writes with automation."""
    window_coordinator.data["device-1"]["window_toggle"] = enabled
    if enabled:
        await window_coordinator.async_set_window_state("device-1", True)
        window_coordinator.client.send_command.assert_awaited_once_with(
            "device-1", [("window_state_info", "open")]
        )
    else:
        with pytest.raises(
            HomeAssistantError, match="when window open detection is enabled"
        ):
            await window_coordinator.async_set_window_state("device-1", True)
        window_coordinator.client.send_command.assert_not_awaited()
