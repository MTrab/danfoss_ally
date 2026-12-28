"""Constants for the Danfoss Ally integration."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path

from homeassistant.const import Platform

CONF_KEY = "key"
CONF_SECRET = "secret"
CONF_EXTERNAL_SENSORS = "external_sensors"
CONF_WINDOW_SENSORS = "window_sensors"
CONF_WINDOW_SENSORS_PENDING_CLOSE = "window_sensors_pending_close"
CONF_ENTITY_ID = "entity_id"

DEFAULT_NAME = "Danfoss"
DOMAIN = "danfoss_ally"
API_TIMEOUT = 30.0
SCAN_INTERVAL = timedelta(minutes=8)
REFRESH_DEVICE_CONCURRENCY = 5
REFRESH_DEVICE_MIN_INTERVAL = 0.10
DEVICE_DISCOVERY_INTERVAL = 600.0
DEGRADED_REFRESH_COOLDOWN = 600.0
HOT_REFRESH_TIMEOUT = 300.0
PENDING_WRITE_TIMEOUT = 60.0
TIMEOUT_RETRY_AFTER = 60.0
CONNECTION_RETRY_AFTER = 120.0
FORBIDDEN_RETRY_AFTER = 1800.0
RATE_LIMIT_RETRY_AFTER = 900.0
SERVER_ERROR_RETRY_AFTER = 600.0
GENERIC_API_RETRY_AFTER = 300.0

EXTERNAL_TEMP_MIN_INTERVAL_COVERED = timedelta(minutes=5)
EXTERNAL_TEMP_MIN_INTERVAL_UNCOVERED = timedelta(minutes=30)
EXTERNAL_TEMP_KEEPALIVE_COVERED = timedelta(minutes=25)
EXTERNAL_TEMP_KEEPALIVE_UNCOVERED = timedelta(hours=2, minutes=45)
EXTERNAL_TEMP_MAX_GAP_COVERED = timedelta(minutes=30)
EXTERNAL_TEMP_MAX_GAP_UNCOVERED = timedelta(hours=3)
EXTERNAL_TEMP_RETRY_INTERVAL = timedelta(minutes=3)

RATE_LIMIT_ERROR_MESSAGE = "Danfoss Ally API rate limit reached (HTTP 429)."
AUTH_FAILED_MESSAGE = (
    "Authentication failed. Check your Consumer Key and Consumer Secret."
)

WINDOW_RESTORE_STORE_KEY = f"{DOMAIN}_window_restore"
WINDOW_RESTORE_STORE_VERSION = 1

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
]

PRESET_PAUSE = "pause"
PRESET_HOLIDAY = "holiday"

ACTION_TYPE_SET_PRESET_TEMPERATURE = "set_preset_temperature"


def _load_integration_version() -> str:
    """Read the integration version from the manifest for outbound identifiers."""
    manifest_path = Path(__file__).with_name("manifest.json")
    try:
        with manifest_path.open(encoding="utf-8") as manifest_file:
            return str(json.load(manifest_file)["version"])
    except (OSError, KeyError, TypeError, ValueError):
        return "unknown"


INTEGRATION_VERSION = _load_integration_version()
USER_AGENT_PREFIX = f"Home-Assistant-Danfoss-Ally-{INTEGRATION_VERSION}"
