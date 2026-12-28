"""Regression tests for Danfoss Ally climate entities."""

from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.climate import ClimateEntity
from homeassistant.components.climate.const import PRESET_HOME, HVACAction, HVACMode
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.danfoss_ally.binary_sensor import (
    BINARY_SENSORS,
    DanfossAllyBinarySensor,
)
from custom_components.danfoss_ally.climate import DanfossAllyClimate
from custom_components.danfoss_ally.const import PRESET_HOLIDAY, PRESET_PAUSE

from external_temperature import (
    INVALID_EXTERNAL_TEMPERATURE_PAYLOAD,
    requires_invalid_marker_fix,
)
from pydanfossally import parse_device_data


class FakeCoordinator:
    """Small coordinator stub for entity tests."""

    def __init__(self, data):
        self.data = data
        self.temperature_calls: list[tuple[str, float, str, dict | None]] = []
        self.mode_temperature_calls: list[tuple[str, float, str, dict | None]] = []
        self.manual_temperature_calls: list[tuple[str, float, dict | None]] = []
        self.external_temperature_calls: list[tuple[str, float | None]] = []
        self.mode_calls: list[tuple[str, str, dict | None]] = []
        self.command_calls: list[tuple[str, list[tuple[str, object]], dict | None]] = []

    async def async_set_mode(self, device_id, mode, *, optimistic_updates=None):
        self.mode_calls.append((device_id, mode, optimistic_updates))
        self.data[device_id] = {**self.data[device_id], **(optimistic_updates or {})}

    async def async_set_temperature(
        self,
        device_id,
        temperature,
        code="manual_mode_fast",
        *,
        optimistic_updates=None,
    ):
        self.temperature_calls.append(
            (device_id, temperature, code, optimistic_updates)
        )
        self.data[device_id] = {**self.data[device_id], **(optimistic_updates or {})}

    async def async_set_temperature_for_mode(
        self,
        device_id,
        temperature,
        mode,
        *,
        optimistic_updates=None,
    ):
        self.mode_temperature_calls.append(
            (device_id, temperature, mode, optimistic_updates)
        )
        self.data[device_id] = {**self.data[device_id], **(optimistic_updates or {})}

    async def async_set_manual_temperature(
        self,
        device_id,
        temperature,
        *,
        optimistic_updates=None,
    ):
        self.manual_temperature_calls.append(
            (device_id, temperature, optimistic_updates)
        )
        self.data[device_id] = {**self.data[device_id], **(optimistic_updates or {})}

    async def async_set_external_temperature(self, device_id, temperature):
        self.external_temperature_calls.append((device_id, temperature))

    async def async_send_commands(
        self, device_id, commands, *, optimistic_updates=None
    ):
        self.command_calls.append((device_id, commands, optimistic_updates))
        self.data[device_id] = {**self.data[device_id], **(optimistic_updates or {})}


def make_device(**overrides):
    """Create a thermostat payload matching the v1 library shape."""
    base = {
        "id": "device-1",
        "isThermostat": True,
        "name": "Living room",
        "model": "Danfoss Ally Thermostat",
        "online": True,
        "window_toggle": True,
        "mode": "manual",
        "manual_mode_fast": 21.0,
        "at_home_setting": 20.0,
        "leaving_home_setting": 17.0,
        "pause_setting": 7.0,
        "holiday_setting": 14.0,
        "temperature": 20.5,
        "battery": 91,
        "window_open": False,
        "work_state": "Heat",
        "output_status": True,
        "lower_temp": 5.0,
        "upper_temp": 30.0,
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_set_temperature_switches_auto_mode_to_manual_override() -> None:
    """Changing setpoint directly should switch scheduled mode to manual."""
    coordinator = FakeCoordinator({"device-1": make_device(mode="at_home")})
    entity = DanfossAllyClimate(coordinator, "device-1")

    await entity.async_set_temperature(temperature=22.0)

    assert coordinator.mode_calls == []
    assert coordinator.manual_temperature_calls == [
        (
            "device-1",
            22.0,
            {"mode": "manual", "manual_mode_fast": 22.0},
        ),
    ]


@pytest.mark.asyncio
async def test_set_temperature_repeats_manual_mode_fast_for_manual_mode() -> None:
    """Manual mode should keep writing the explicit manual setpoint."""
    coordinator = FakeCoordinator({"device-1": make_device(mode="manual")})
    entity = DanfossAllyClimate(coordinator, "device-1")

    await entity.async_set_temperature(temperature=23.0)

    assert coordinator.mode_calls == []
    assert coordinator.manual_temperature_calls == [
        (
            "device-1",
            23.0,
            {"mode": "manual", "manual_mode_fast": 23.0},
        ),
    ]


@pytest.mark.asyncio
async def test_set_preset_temperature_switches_to_requested_schedule_mode() -> None:
    """Preset-targeted writes should activate the matching Danfoss mode."""
    coordinator = FakeCoordinator({"device-1": make_device(mode="manual")})
    entity = DanfossAllyClimate(coordinator, "device-1")

    await entity.async_set_temperature(temperature=19.0, preset_mode=PRESET_HOME)

    assert coordinator.mode_temperature_calls == [
        (
            "device-1",
            19.0,
            "at_home",
            {"mode": "at_home", "at_home_setting": 19.0},
        ),
    ]


def test_preset_modes_only_expose_supported_api_presets() -> None:
    """Only real API-backed presets should be exposed."""
    coordinator = FakeCoordinator({"device-1": make_device(mode="manual")})
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.preset_modes == [PRESET_HOME, "away", PRESET_PAUSE, PRESET_HOLIDAY]


def test_manual_mode_has_no_preset() -> None:
    """Manual is a mode, not a preset."""
    coordinator = FakeCoordinator({"device-1": make_device(mode="manual")})
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.preset_mode is None


def test_holiday_mode_maps_to_holiday_preset() -> None:
    """Holiday should be exposed as a single preset."""
    coordinator = FakeCoordinator({"device-1": make_device(mode="holiday")})
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.preset_mode == PRESET_HOLIDAY


@pytest.mark.parametrize("model", ["Danfoss Ally Thermostat", "Icon RT"])
def test_vacation_at_home_reports_auto_without_a_preset(model: str) -> None:
    """Vacation at home follows a schedule without exposing a writable preset."""
    coordinator = FakeCoordinator(
        {"device-1": make_device(mode="holiday_sat", model=model)}
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.state == HVACMode.AUTO
    assert entity.preset_mode is None


def test_vacation_at_home_target_uses_active_setpoint() -> None:
    """Vacation at home reports temp_set, not the last manual setpoint."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                mode="holiday_sat",
                temp_set=20.0,
                manual_mode_fast=17.0,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_target_temperature == 20.0


def test_vacation_at_home_without_temp_set_keeps_manual_setpoint() -> None:
    """Without temp_set, vacation at home keeps the manual_mode_fast fallback."""
    coordinator = FakeCoordinator(
        {"device-1": make_device(mode="holiday_sat", manual_mode_fast=17.0)}
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_target_temperature == 17.0


def test_vacation_at_home_manual_setpoint_change_reports_manual_setpoint() -> None:
    """A manual setpoint change in vacation at home still wins over temp_set."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                mode="holiday_sat",
                temp_set=20.0,
                manual_mode_fast=17.0,
                SetpointChangeSource="Manual",
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_target_temperature == 17.0


@pytest.mark.parametrize("mode", [None, "some_future_mode"])
def test_unknown_or_missing_mode_keeps_manual_setpoint(mode: str | None) -> None:
    """Only vacation at home reads temp_set; other unmapped modes are unchanged."""
    coordinator = FakeCoordinator(
        {"device-1": make_device(mode=mode, temp_set=20.0, manual_mode_fast=17.0)}
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_target_temperature == 17.0


def test_current_temperature_prefers_external_sensor_when_radiator_is_covered() -> None:
    """Covered radiators should expose the external sensor temperature as current."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                radiator_covered=True,
                external_sensor_temperature=19.5,
                temperature=25.0,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_current_temperature == 19.5


def test_current_temperature_prefers_external_sensor_when_available() -> None:
    """External sensor readings should override local temperature when present."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                radiator_covered=False,
                external_sensor_temperature=18.5,
                temperature=25.0,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_current_temperature == 18.5


def test_current_temperature_prefers_ext_measured_rs_when_available() -> None:
    """The raw external sensor value should also override local temperature."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                radiator_covered=False,
                ext_measured_rs=25.0,
                temperature=20.7,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_current_temperature == 25.0


@requires_invalid_marker_fix
def test_current_temperature_ignores_invalid_external_sensor_marker() -> None:
    """The raw Zigbee invalid marker (0x8000) must not become the room temperature."""
    parsed = parse_device_data(INVALID_EXTERNAL_TEMPERATURE_PAYLOAD)
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                radiator_covered=False,
                ext_measured_rs=parsed["ext_measured_rs"],
                temperature=parsed["temperature"],
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_current_temperature == 20.9


def test_current_temperature_ignores_disabled_external_sensor_value() -> None:
    """A disabled external sensor (-80) should fall back to the local reading."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                radiator_covered=False,
                ext_measured_rs=-80.0,
                temperature=19.5,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.native_current_temperature == 19.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (25.0, 25.0),
        ("25.5", 25.5),
        (None, None),
        ("", None),
        ("unknown", None),
        ("unavailable", None),
    ],
)
async def test_set_external_temperature_delegates_without_forcing_mode(raw, expected):
    """External temperature service delegates parsing and leaves mode intact."""
    coordinator = FakeCoordinator({"device-1": make_device(radiator_covered=False)})
    entity = DanfossAllyClimate(coordinator, "device-1")

    await entity.async_set_external_temperature(temperature=raw)

    assert coordinator.external_temperature_calls == [("device-1", expected)]
    assert coordinator.data["device-1"]["radiator_covered"] is False


@pytest.mark.asyncio
async def test_set_window_state_open_delegates_to_coordinator() -> None:
    """The manual service should use the coordinator's window command."""
    coordinator = FakeCoordinator({"device-1": make_device(window_toggle=True)})
    coordinator.async_set_window_state = AsyncMock()
    entity = DanfossAllyClimate(coordinator, "device-1")

    await entity.async_set_window_state_open(window_open=True)

    coordinator.async_set_window_state.assert_awaited_once_with("device-1", True)


def test_hvac_action_uses_valve_opening_before_work_state() -> None:
    """Valve opening should override stale work_state readings."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=None,
                valve_opening=0,
                work_state="Heat",
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "idle"


def test_hvac_action_prefers_no_heat_work_state_over_output_status() -> None:
    """A NoHeat work_state should not be forced into heating by output_status."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=True,
                work_state="NoHeat",
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "idle"


def test_hvac_action_uses_heat_work_state_when_valve_opening_missing() -> None:
    """A Heat work_state should still report heating without valve telemetry."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=True,
                work_state="Heat",
                valve_opening=None,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "heating"


def test_hvac_action_uses_valve_opening_for_heat_work_state() -> None:
    """Valve opening should confirm active heating when Heat is reported."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=None,
                valve_opening=18,
                work_state="Heat",
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "heating"


def test_hvac_action_reports_idle_for_cool_work_state_without_active_suffix() -> None:
    """A bare Cool work_state without the _active suffix is idle, not cooling.

    Observed on a live Icon2 Living Room reading: work_state="Cool",
    output_status="Inactive", temp_current=21.3 vs a 20.5 setpoint (+0.8 K,
    below Danfoss's +2 K cooling-engagement threshold), and no flow indicator
    shown in the Ally app.
    """
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=False,
                work_state="Cool",
                valve_opening=None,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "idle"


def test_hvac_action_reports_cooling_for_cool_active_work_state() -> None:
    """The cool_active work_state is the device's explicit call for cooling.

    Observed on a live Icon2 Bedroom reading: work_state="cool_active",
    output_status="active", temp_current=21.2 vs a 19.0 setpoint (+2.2 K,
    above Danfoss's +2 K cooling-engagement threshold), matching the flow
    indicator shown in the Ally app.
    """
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=True,
                work_state="cool_active",
                valve_opening=None,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "cooling"


def test_hvac_action_reports_idle_for_heat_work_state_without_telemetry() -> None:
    """A bare Heat work_state without valve or actuator telemetry is idle."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=None,
                work_state="Heat",
                valve_opening=None,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "idle"


def test_hvac_action_work_state_comparison_is_case_insensitive() -> None:
    """work_state casing must not affect the active-suffix comparison."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=None,
                work_state="Cool_Active",
                valve_opening=None,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "cooling"


def test_hvac_action_falls_back_to_output_status_without_work_state() -> None:
    """Devices without work_state should still use output_status as a fallback."""
    coordinator = FakeCoordinator(
        {
            "device-1": make_device(
                output_status=False,
                work_state=None,
                valve_opening=None,
            )
        }
    )
    entity = DanfossAllyClimate(coordinator, "device-1")

    assert entity.hvac_action.value == "idle"


def test_climate_temperature_api_compatibility() -> None:
    device = make_device()
    device.pop("temperature")
    entity = DanfossAllyClimate(FakeCoordinator({"device-1": device}), "device-1")

    assert entity.native_current_temperature == entity.native_target_temperature == 21.0

    if hasattr(ClimateEntity, "native_temperature_unit"):
        assert entity.native_temperature_unit == UnitOfTemperature.CELSIUS
        assert not {
            "_attr_temperature_unit",
            "current_temperature",
            "target_temperature",
        }.intersection(vars(DanfossAllyClimate))
    else:
        assert entity.temperature_unit == UnitOfTemperature.CELSIUS
        assert entity.current_temperature == 21.0
        assert entity.target_temperature == 21.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("units", "current", "target"),
    [(METRIC_SYSTEM, 20.0, 25.0), (US_CUSTOMARY_SYSTEM, 68.0, 77.0)],
)
async def test_published_climate_temperatures(tmp_path, units, current, target) -> None:
    """Home Assistant should publish temperatures in its configured unit."""
    hass = HomeAssistant(str(tmp_path))
    hass.config.units = units
    logger = logging.getLogger(__name__)
    coordinator = DataUpdateCoordinator(hass, logger, config_entry=None, name="ally")
    coordinator.async_set_updated_data(
        {"device-1": make_device(temperature=20.0, manual_mode_fast=25.0)}
    )
    entity = DanfossAllyClimate(coordinator, "device-1")
    platform = EntityPlatform(
        hass=hass,
        logger=logger,
        domain="climate",
        platform_name="danfoss_ally",
        platform=None,
        scan_interval=timedelta(minutes=8),
        entity_namespace=None,
    )
    try:
        entity.entity_id = "climate.living_room"
        entity.add_to_platform_start(hass, platform, None)
        await entity.add_to_platform_finish()
        state = hass.states.get(entity.entity_id)
        assert state is not None
        assert state.attributes["current_temperature"] == current
        assert state.attributes["temperature"] == target

        coordinator.data["device-1"].pop("temperature")
        coordinator.async_set_updated_data(coordinator.data)
        state = hass.states.get(entity.entity_id)
        assert state is not None
        assert state.attributes["current_temperature"] == target
        assert state.attributes["temperature"] == target
    finally:
        await entity.async_remove()
        await hass.async_stop()


@pytest.mark.parametrize(
    ("enabled", "active", "work_state", "expected"),
    [
        (True, True, "NoHeat", HVACAction.PREHEATING),
        (True, True, "heat_active", HVACAction.PREHEATING),
        (True, False, "NoHeat", HVACAction.IDLE),
        (False, True, "NoHeat", HVACAction.IDLE),
        (None, True, "NoHeat", HVACAction.IDLE),
        (True, None, "NoHeat", HVACAction.IDLE),
        (True, False, "heat_active", HVACAction.HEATING),
    ],
)
def test_hvac_action_matches_preheating_sensor(enabled, active, work_state, expected):
    device = make_device(work_state=work_state)
    if enabled is not None:
        device["switch"] = enabled
    if active is not None:
        device["switch_state"] = active
    coordinator = FakeCoordinator({"device-1": device})
    climate = DanfossAllyClimate(coordinator, "device-1")
    description = next(item for item in BINARY_SENSORS if item.key == "pre_heating")
    preheating = DanfossAllyBinarySensor(coordinator, "device-1", description)

    assert climate.hvac_action == expected
    assert preheating.is_on == (expected == HVACAction.PREHEATING)
