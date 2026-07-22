"""Shared, dependency-free contracts for the telemetry build and write bridge."""

from __future__ import annotations

import hashlib
import json
from typing import Any

WRITE_SCHEMA = "telemetry-write/1.0"
RECEIPT_SCHEMA = "telemetry-write-receipt/1.0"
REJECTION_SCHEMA = "telemetry-write-rejection/1.0"
REGISTRY_SCHEMA = "static-simulator-registry/1.0"
REGISTRY_PROFILE = "static-telemetry/1.0"
READ_SCHEMA = "static-telemetry-read/1.0"

TITLE_PREFIX = "[TEL]"
APPROVAL_LABEL = "write-approved"

REPOSITORY_ID = 1_308_256_480
REPOSITORY_NODE_ID = "R_kgDOTfpo4A"
REPOSITORY_NAME = "kody-w/static-telemetry"

INTERVAL_MINUTES = 15
POINTS_PER_SERIES = 672
WINDOW_DAYS = 7

SEVERITIES = ("info", "warning", "critical")
ALERT_STATUSES = ("active", "acknowledged", "closed")
UPDATE_STATUSES = ("acknowledged", "closed")
STATUS_TRANSITIONS = {
    "active": frozenset({"acknowledged", "closed"}),
    "acknowledged": frozenset({"closed"}),
    "closed": frozenset(),
}

# Rules-as-data: unit, base, daily amplitude, weekly amplitude, jitter
# amplitude, clamp minimum, and clamp maximum.
SENSOR_TYPES: dict[str, tuple[str, float, float, float, float, float, float]] = {
    "fuser_temperature": ("C", 158.0, 6.0, 2.0, 1.4, 20.0, 220.0),
    "power_draw": ("W", 46.0, 9.0, 3.0, 2.2, 0.0, 400.0),
    "battery_charge": ("%", 74.0, 14.0, 4.0, 1.8, 0.0, 100.0),
    "supply_level": ("%", 58.0, 3.0, 8.0, 1.1, 0.0, 100.0),
    "ambient_humidity": ("%RH", 41.0, 6.0, 3.0, 1.6, 0.0, 100.0),
    "vibration": ("mm/s", 1.9, 0.5, 0.2, 0.22, 0.0, 60.0),
    "spindle_vibration": ("mm/s", 3.1, 0.9, 0.3, 0.3, 0.0, 60.0),
    "case_temperature": ("C", 3.6, 0.8, 0.3, 0.25, -10.0, 30.0),
    "feeder_load": ("%", 61.0, 12.0, 4.0, 2.5, 0.0, 160.0),
}

COMMAND_KEYS = frozenset({"schema", "operation", "entity", "record"})
CREATE_ALERT_REQUIRED_KEYS = frozenset({"alert_type"})
CREATE_ALERT_OPTIONAL_KEYS = frozenset(
    {"sensor_code", "sensor_id", "severity", "threshold", "note"}
)
UPDATE_ALERT_REQUIRED_KEYS = frozenset({"alert_code", "status"})
UPDATE_ALERT_OPTIONAL_KEYS: frozenset[str] = frozenset()
SUPPORTED_OPERATIONS = frozenset({("create", "alerts"), ("update", "alerts")})

THRESHOLD_MIN = -1_000_000.0
THRESHOLD_MAX = 1_000_000.0
MANUAL_ALERT_CODE_START = 900_001

DISTRIBUTION_BASE = "https://kody-w.github.io/static-telemetry/"
RAW_BASE = (
    "https://raw.githubusercontent.com/kody-w/static-telemetry/main/"
)
REPOSITORY_URL = "https://github.com/kody-w/static-telemetry"
API_BASE = f"{DISTRIBUTION_BASE}api/v1/"

SEMANTIC_JSON = "application/json; charset=utf-8"
PAGES_JSON = "application/json; charset=utf-8"
RAW_JSON = "text/plain; charset=utf-8"
SEMANTIC_SCHEMA = "application/schema+json; charset=utf-8"


def canonical_compact_json(value: Any) -> str:
    """Return the single canonical representation used for command receipts."""
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )


def command_sha256(command: dict[str, Any]) -> str:
    return hashlib.sha256(
        canonical_compact_json(command).encode("utf-8")
    ).hexdigest()


def receipt_id(
    repository_id: int,
    repository_node_id: str,
    issue_node_id: str,
    command_hash: str,
) -> str:
    material = (
        f"{repository_id}:{repository_node_id}:{issue_node_id}:{command_hash}"
    ).encode("ascii")
    return hashlib.sha256(material).hexdigest()
