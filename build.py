#!/usr/bin/env python3
"""Build deterministic static industrial-telemetry fixtures using only Python stdlib.

data/source.json (compact authored truth and write-receipt ledger) expands
into read-only JSON: a distribution registry, schemas, a sensor registry, an
alert feed, and one 7-day 15-minute time series per sensor. Every identifier is
UUIDv5-derived from an immutable authored key, every timestamp derives from the
fixed epoch, and every reading value is a pure function of (sensor_id, point
index) via sin/cos waves plus a SHA-256 keyed jitter — no wall clock or
randomness.

Sensors map onto the companion Static Dynamics 365 fixture: asset-mounted
sensors carry matching msdyn_customerassetid + asset name join keys, and site
sensors carry matching accountid + CRM case ticket join keys, so agents can join
telemetry <-> CRM asset <-> work order across both static APIs.

Usage:
  python3 build.py           # regenerate published JSON and registries
  python3 build.py --check   # rebuild to a temp area, fail on any byte diff
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from telemetry_contract import (
    ALERT_STATUSES,
    COMMAND_KEYS,
    CREATE_ALERT_OPTIONAL_KEYS,
    CREATE_ALERT_REQUIRED_KEYS,
    DISTRIBUTION_BASE,
    INTERVAL_MINUTES,
    MANUAL_ALERT_CODE_START,
    PAGES_JSON,
    POINTS_PER_SERIES,
    RAW_BASE,
    RAW_JSON,
    READ_SCHEMA,
    RECEIPT_SCHEMA,
    REGISTRY_PROFILE,
    REGISTRY_SCHEMA,
    REJECTION_SCHEMA,
    REPOSITORY_ID,
    REPOSITORY_NAME,
    REPOSITORY_NODE_ID,
    REPOSITORY_URL,
    SENSOR_TYPES,
    SEMANTIC_JSON,
    SEMANTIC_SCHEMA,
    SEVERITIES,
    STATUS_TRANSITIONS,
    SUPPORTED_OPERATIONS,
    THRESHOLD_MAX,
    THRESHOLD_MIN,
    UPDATE_ALERT_OPTIONAL_KEYS,
    UPDATE_ALERT_REQUIRED_KEYS,
    UPDATE_STATUSES,
    WINDOW_DAYS,
    WRITE_SCHEMA,
    command_sha256,
    receipt_id,
)

ROOT = Path(__file__).resolve().parent
SOURCE_PATH = ROOT / "data" / "source.json"
API_REL = Path("site") / "api" / "v1"
PUBLISHED_JSON_REL = Path("site")

REPO_SLUG = "static-telemetry"
POINTS = POINTS_PER_SERIES
if POINTS != WINDOW_DAYS * 24 * 60 // INTERVAL_MINUTES:
    raise RuntimeError("telemetry cadence constants are inconsistent")

UTC_PATTERN = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:"
    r"[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$"
)
GUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
SENSOR_KEY_PATTERN = re.compile(r"^TEL-([0-9]{4})$")
ALERT_KEY_PATTERN = re.compile(r"^ALT-([0-9]{6})$")


class BuildError(ValueError):
    """Raised when the authored source or generated data is invalid."""


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        allow_nan=False,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
        separators=(",", ": "),
    ) + "\n"


def parse_utc(value: str) -> datetime:
    if not isinstance(value, str) or not UTC_PATTERN.fullmatch(value):
        raise BuildError(f"datetime must be canonical UTC with milliseconds: {value!r}")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def record_guid(namespace: uuid.UUID, entity: str, key: int | str) -> str:
    return str(uuid.uuid5(namespace, f"{REPO_SLUG}/{entity}/{key}"))


def sensor_sequence(sensor_key: str) -> int:
    match = (
        SENSOR_KEY_PATTERN.fullmatch(sensor_key)
        if isinstance(sensor_key, str)
        else None
    )
    if match is None or int(match.group(1)) < 1:
        raise BuildError(f"invalid authored sensor key: {sensor_key!r}")
    return int(match.group(1))


def alert_sequence(alert_key: str) -> int:
    match = (
        ALERT_KEY_PATTERN.fullmatch(alert_key)
        if isinstance(alert_key, str)
        else None
    )
    if match is None or int(match.group(1)) < 260100:
        raise BuildError(f"invalid authored alert key: {alert_key!r}")
    return int(match.group(1))


def sensor_id_from_key(namespace: uuid.UUID, sensor_key: str) -> str:
    # Keep the original UUIDv5 name vector while making source order irrelevant.
    return record_guid(
        namespace,
        "sensors",
        sensor_sequence(sensor_key) - 1,
    )


def alert_id_from_key(namespace: uuid.UUID, alert_key: str) -> str:
    # The authored code is the identity; this offset preserves seeded UUIDs.
    return record_guid(
        namespace,
        "alerts",
        alert_sequence(alert_key) - 260100,
    )


def jitter(sensor_id: str, index: int) -> float:
    """Deterministic pseudo-noise in [-1, 1] from SHA-256 of (sensor_id, index)."""
    seed = hashlib.sha256(f"{sensor_id}/{index}".encode("utf-8")).hexdigest()
    return (int(seed[:8], 16) / 0xFFFFFFFF) * 2.0 - 1.0


def _reject_json_constant(value: str) -> None:
    raise BuildError(f"non-standard JSON constant is not allowed: {value}")


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise BuildError(f"duplicate JSON key is not allowed: {key!r}")
        result[key] = value
    return result


def load_source() -> dict[str, Any]:
    with SOURCE_PATH.open("r", encoding="utf-8") as handle:
        return json.load(
            handle,
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
        )


def require_string(value: Any, path: str, maximum: int = 200) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise BuildError(f"{path} must be a non-empty trimmed string")
    if len(value) > maximum:
        raise BuildError(f"{path} is longer than {maximum} characters")
    return value


def require_guid(value: Any, path: str) -> str:
    require_string(value, path, maximum=36)
    if not GUID_PATTERN.fullmatch(value):
        raise BuildError(f"{path} must be a canonical lowercase GUID")
    return value


def require_finite_number(
    value: Any,
    path: str,
    minimum: float,
    maximum: float,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BuildError(f"{path} must be a number")
    # Compare arbitrary-size integers before conversion so float() cannot
    # overflow and every failure remains a normal validation error.
    if value < minimum or value > maximum:
        raise BuildError(
            f"{path} must be between {minimum:g} and {maximum:g}"
        )
    try:
        normalized = float(value)
    except OverflowError as exc:
        raise BuildError(f"{path} is outside the supported range") from exc
    if not math.isfinite(normalized):
        raise BuildError(f"{path} must be finite")
    return normalized


def validate_source(source: dict[str, Any]) -> None:
    expected = {
        "epoch", "namespace", "repository", "tenant", "assets", "sites",
        "sensors", "anomalies", "manual_alerts", "write_receipts",
    }
    if not isinstance(source, dict) or set(source) != expected:
        raise BuildError("source fields do not match the source contract")
    for collection in (
        "assets",
        "sites",
        "sensors",
        "anomalies",
        "manual_alerts",
        "write_receipts",
    ):
        if not isinstance(source[collection], list):
            raise BuildError(f"source.{collection} must be an array")
    epoch = parse_utc(source["epoch"])
    if iso(epoch) != source["epoch"]:
        raise BuildError("epoch must be canonical UTC with millisecond precision")
    namespace = require_string(source["namespace"], "source.namespace", maximum=36)
    if str(uuid.UUID(namespace)) != namespace:
        raise BuildError("namespace must be a canonical lowercase UUID")
    repository = source["repository"]
    if (
        not isinstance(repository, dict)
        or set(repository) != {"id", "node_id", "name"}
        or type(repository["id"]) is not int
        or repository["id"] != REPOSITORY_ID
        or repository["node_id"] != REPOSITORY_NODE_ID
        or repository["name"] != REPOSITORY_NAME
    ):
        raise BuildError("source.repository identity is not canonical")
    tenant = source["tenant"]
    if not isinstance(tenant, dict) or set(tenant) != {"name", "network", "crm"}:
        raise BuildError("source.tenant fields do not match the source contract")
    if tenant["name"] != "Aster Lane Office Systems":
        raise BuildError("tenant name does not match the shared fixture world")

    asset_ids: set[str] = set()
    for index, row in enumerate(source["assets"]):
        if not isinstance(row, list) or len(row) != 5:
            raise BuildError(f"asset source row {index} is malformed")
        asset_id = require_guid(row[0], f"source.assets[{index}][0]")
        require_string(row[1], f"source.assets[{index}][1]")
        require_guid(row[2], f"source.assets[{index}][2]")
        require_string(row[3], f"source.assets[{index}][3]")
        require_string(row[4], f"source.assets[{index}][4]")
        if asset_id in asset_ids:
            raise BuildError(f"duplicate asset id: {asset_id}")
        asset_ids.add(asset_id)

    for index, row in enumerate(source["sites"]):
        if not isinstance(row, list) or len(row) != 5:
            raise BuildError(f"site source row {index} is malformed")
        require_guid(row[0], f"source.sites[{index}][0]")
        require_string(row[1], f"source.sites[{index}][1]")
        require_string(row[2], f"source.sites[{index}][2]")
        require_string(row[3], f"source.sites[{index}][3]")
        if not re.fullmatch(r"CAS-[0-9]{6}", row[4]):
            raise BuildError(f"source.sites[{index}][4] must be a CAS-xxxxxx ticket")

    covered_targets: set[tuple[str, int]] = set()
    sensor_keys: set[str] = set()
    for index, row in enumerate(source["sensors"]):
        if not isinstance(row, list) or len(row) != 4:
            raise BuildError(f"sensor source row {index} is malformed")
        sensor_key, type_key, mount, target = row
        sensor_sequence(sensor_key)
        if sensor_key in sensor_keys:
            raise BuildError(f"duplicate authored sensor key: {sensor_key}")
        sensor_keys.add(sensor_key)
        if type_key not in SENSOR_TYPES:
            raise BuildError(f"unknown sensor type at row {index}: {type_key!r}")
        if mount not in {"asset", "site"}:
            raise BuildError(f"sensor mount must be 'asset' or 'site' at row {index}")
        pool = source["assets"] if mount == "asset" else source["sites"]
        if type(target) is not int or not 0 <= target < len(pool):
            raise BuildError(f"sensor target index out of range at row {index}")
        covered_targets.add((mount, target))
    for index in range(len(source["assets"])):
        if ("asset", index) not in covered_targets:
            raise BuildError(f"asset {index} has no sensor — every asset must be covered")
    for index in range(len(source["sites"])):
        if ("site", index) not in covered_targets:
            raise BuildError(f"site {index} has no sensor — every site must be covered")

    alert_keys: set[str] = set()
    for index, row in enumerate(source["anomalies"]):
        if not isinstance(row, list) or len(row) != 10:
            raise BuildError(f"anomaly source row {index} is malformed")
        (
            alert_key,
            sensor_key,
            alert_type,
            severity,
            threshold,
            magnitude,
            start,
            end,
            status,
            title,
        ) = row
        alert_number = alert_sequence(alert_key)
        if alert_number >= MANUAL_ALERT_CODE_START:
            raise BuildError(
                f"anomaly {index} key overlaps the manual alert range"
            )
        if alert_key in alert_keys:
            raise BuildError(f"duplicate authored alert key: {alert_key}")
        alert_keys.add(alert_key)
        if sensor_key not in sensor_keys:
            raise BuildError(f"anomaly {index} sensor key does not resolve")
        require_string(alert_type, f"source.anomalies[{index}][2]")
        if severity not in SEVERITIES:
            raise BuildError(f"anomaly {index} severity must be one of {SEVERITIES}")
        require_finite_number(
            threshold,
            f"source.anomalies[{index}].threshold",
            THRESHOLD_MIN,
            THRESHOLD_MAX,
        )
        normalized_magnitude = require_finite_number(
            magnitude,
            f"source.anomalies[{index}].magnitude",
            0.0,
            THRESHOLD_MAX,
        )
        if normalized_magnitude <= 0:
            raise BuildError(f"anomaly {index} magnitude must be positive")
        if type(start) is not int or type(end) is not int or not 0 <= start < end < POINTS:
            raise BuildError(f"anomaly {index} window must satisfy 0 <= start < end < {POINTS}")
        if status not in ALERT_STATUSES:
            raise BuildError(f"anomaly {index} status must be one of {ALERT_STATUSES}")
        require_string(title, f"source.anomalies[{index}][9]")

    for index, row in enumerate(source["manual_alerts"]):
        if not isinstance(row, list) or len(row) != 7:
            raise BuildError(f"manual alert source row {index} is malformed")
        (
            alert_key,
            sensor_key,
            alert_type,
            severity,
            threshold,
            note,
            status,
        ) = row
        if alert_sequence(alert_key) < MANUAL_ALERT_CODE_START:
            raise BuildError(
                f"manual alert {index} key is outside the manual range"
            )
        if alert_key in alert_keys:
            raise BuildError(f"duplicate authored alert key: {alert_key}")
        alert_keys.add(alert_key)
        if sensor_key not in sensor_keys:
            raise BuildError(f"manual alert {index} sensor key does not resolve")
        require_string(alert_type, f"source.manual_alerts[{index}][2]")
        if severity not in SEVERITIES:
            raise BuildError(f"manual alert {index} severity must be one of {SEVERITIES}")
        require_finite_number(
            threshold,
            f"source.manual_alerts[{index}].threshold",
            THRESHOLD_MIN,
            THRESHOLD_MAX,
        )
        require_string(note, f"source.manual_alerts[{index}][5]", maximum=400)
        if status not in ALERT_STATUSES:
            raise BuildError(f"manual alert {index} status must be one of {ALERT_STATUSES}")

    validate_receipt_ledger(source)


def _require_exact_object(
    value: Any,
    keys: set[str] | frozenset[str],
    path: str,
) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise BuildError(f"{path} fields do not match the source contract")
    return value


def validate_receipt_ledger(source: dict[str, Any]) -> None:
    entry_keys = {
        "repository_id",
        "repository_node_id",
        "issue_node_id",
        "issue_number",
        "command_sha256",
        "command",
        "receipt",
    }
    receipt_keys = {
        "schema",
        "ok",
        "receipt_id",
        "repository_id",
        "repository_node_id",
        "issue_node_id",
        "issue_number",
        "command_sha256",
        "operation",
        "entity",
        "changed",
        "replayed",
        "result",
        "read_url",
    }
    namespace = uuid.UUID(source["namespace"])
    sensor_keys = {row[0] for row in source["sensors"]}
    sensor_ids = {
        sensor_id_from_key(namespace, sensor_key): sensor_key
        for sensor_key in sensor_keys
    }
    anomaly_rows = {row[0]: row for row in source["anomalies"]}
    manual_rows = {row[0]: row for row in source["manual_alerts"]}
    alert_rows = {**anomaly_rows, **manual_rows}
    seen_issue_numbers: set[int] = set()
    seen_issue_nodes: set[str] = set()
    created_alert_keys: set[str] = set()
    final_receipt_status: dict[str, str] = {}

    def resolve_sensor_key(record: dict[str, Any], path: str) -> str:
        selectors = {
            key for key in ("sensor_code", "sensor_id") if key in record
        }
        if len(selectors) != 1:
            raise BuildError(f"{path} must contain exactly one sensor selector")
        if "sensor_code" in selectors:
            sensor_key = record["sensor_code"]
            if sensor_key not in sensor_keys:
                raise BuildError(f"{path}.sensor_code does not resolve")
            return sensor_key
        sensor_id = record["sensor_id"]
        sensor_key = (
            sensor_ids.get(sensor_id)
            if isinstance(sensor_id, str)
            else None
        )
        if sensor_key is None:
            raise BuildError(f"{path}.sensor_id does not resolve")
        return sensor_key

    for index, raw_entry in enumerate(source["write_receipts"]):
        path = f"source.write_receipts[{index}]"
        entry = _require_exact_object(raw_entry, entry_keys, path)
        if (
            entry["repository_id"] != source["repository"]["id"]
            or entry["repository_node_id"]
            != source["repository"]["node_id"]
        ):
            raise BuildError(f"{path} repository identity is inconsistent")
        issue_node_id = entry["issue_node_id"]
        if (
            not isinstance(issue_node_id, str)
            or re.fullmatch(
                r"[A-Za-z0-9_+=/\-]{1,100}", issue_node_id
            )
            is None
        ):
            raise BuildError(f"{path}.issue_node_id is invalid")
        issue_number = entry["issue_number"]
        if type(issue_number) is not int or issue_number < 1:
            raise BuildError(f"{path}.issue_number must be a positive integer")
        if issue_number in seen_issue_numbers:
            raise BuildError(f"duplicate receipt issue number: {issue_number}")
        if issue_node_id in seen_issue_nodes:
            raise BuildError(f"duplicate receipt issue node: {issue_node_id}")
        seen_issue_numbers.add(issue_number)
        seen_issue_nodes.add(issue_node_id)

        command = _require_exact_object(
            entry["command"], COMMAND_KEYS, f"{path}.command"
        )
        if command["schema"] != WRITE_SCHEMA:
            raise BuildError(f"{path}.command has the wrong schema")
        if (
            type(command["operation"]) is not str
            or type(command["entity"]) is not str
        ):
            raise BuildError(
                f"{path}.command operation and entity must be strings"
            )
        pair = (command["operation"], command["entity"])
        if pair not in SUPPORTED_OPERATIONS:
            raise BuildError(f"{path}.command has an unsupported operation")
        if not isinstance(command["record"], dict):
            raise BuildError(f"{path}.command.record must be an object")
        record_keys = set(command["record"])
        required_record_keys = (
            CREATE_ALERT_REQUIRED_KEYS
            if pair[0] == "create"
            else UPDATE_ALERT_REQUIRED_KEYS
        )
        optional_record_keys = (
            CREATE_ALERT_OPTIONAL_KEYS
            if pair[0] == "create"
            else UPDATE_ALERT_OPTIONAL_KEYS
        )
        if (
            not set(required_record_keys) <= record_keys
            or record_keys
            - set(required_record_keys)
            - set(optional_record_keys)
        ):
            raise BuildError(f"{path}.command.record keys are invalid")
        try:
            expected_hash = command_sha256(command)
        except (TypeError, ValueError) as exc:
            raise BuildError(f"{path}.command is not strict JSON") from exc
        if entry["command_sha256"] != expected_hash:
            raise BuildError(f"{path}.command_sha256 does not match command")

        receipt = _require_exact_object(
            entry["receipt"], receipt_keys, f"{path}.receipt"
        )
        expected_receipt_id = receipt_id(
            entry["repository_id"],
            entry["repository_node_id"],
            issue_node_id,
            expected_hash,
        )
        expected_values = {
            "schema": RECEIPT_SCHEMA,
            "ok": True,
            "receipt_id": expected_receipt_id,
            "repository_id": entry["repository_id"],
            "repository_node_id": entry["repository_node_id"],
            "issue_node_id": issue_node_id,
            "issue_number": issue_number,
            "command_sha256": expected_hash,
            "operation": pair[0],
            "entity": pair[1],
            "changed": True,
            "replayed": False,
        }
        for key, expected_value in expected_values.items():
            if receipt[key] != expected_value:
                raise BuildError(f"{path}.receipt.{key} is inconsistent")
        if (
            not isinstance(receipt["read_url"], str)
            or not receipt["read_url"].endswith(
                f"/api/v1/alerts.json?receipt={expected_receipt_id}"
            )
        ):
            raise BuildError(f"{path}.receipt.read_url is inconsistent")

        result = receipt["result"]
        if pair[0] == "create":
            result = _require_exact_object(
                result,
                {
                    "alert_key",
                    "alert_code",
                    "alert_id",
                    "sensor_key",
                    "sensor_code",
                    "status",
                },
                f"{path}.receipt.result",
            )
            alert_key = result["alert_key"]
            if (
                alert_key != result["alert_code"]
                or alert_key not in manual_rows
            ):
                raise BuildError(f"{path}.receipt has an invalid alert key")
            if alert_key in created_alert_keys:
                raise BuildError(
                    f"{path}.receipt reuses an existing alert identity"
                )
            if alert_key in final_receipt_status:
                raise BuildError(
                    f"{path}.receipt create is out of ledger order"
                )
            created_alert_keys.add(alert_key)
            if result["alert_id"] != alert_id_from_key(
                namespace, alert_key
            ):
                raise BuildError(f"{path}.receipt has an invalid alert_id")
            command_record = command["record"]
            sensor_key = resolve_sensor_key(
                command_record, f"{path}.command.record"
            )
            if (
                result["sensor_key"] != sensor_key
                or result["sensor_code"] != sensor_key
                or result["status"] != "active"
            ):
                raise BuildError(f"{path}.receipt create result is invalid")
            command_threshold = require_finite_number(
                command_record.get("threshold", 0.0),
                f"{path}.command.record.threshold",
                THRESHOLD_MIN,
                THRESHOLD_MAX,
            )
            note = command_record.get(
                "note", "Manual operator observation."
            )
            if not isinstance(note, str) or note != note.strip():
                raise BuildError(f"{path}.command.record.note is invalid")
            expected_manual = [
                alert_key,
                sensor_key,
                command_record.get("alert_type"),
                command_record.get("severity", "warning"),
                command_threshold,
                note,
            ]
            if manual_rows[alert_key][:6] != expected_manual:
                raise BuildError(
                    f"{path}.receipt no longer identifies its original alert"
                )
            final_receipt_status[alert_key] = "active"
        else:
            result = _require_exact_object(
                result,
                {
                    "alert_key",
                    "alert_code",
                    "previous_status",
                    "status",
                    "changed",
                },
                f"{path}.receipt.result",
            )
            alert_key = result["alert_key"]
            if (
                alert_key != result["alert_code"]
                or alert_key not in alert_rows
            ):
                raise BuildError(f"{path}.receipt has an invalid alert key")
            if (
                result["previous_status"] not in ALERT_STATUSES
                or result["status"] not in ALERT_STATUSES
                or result["changed"] != ["status"]
            ):
                raise BuildError(f"{path}.receipt update result is invalid")
            command_record = command["record"]
            if (
                command_record.get("alert_code") != alert_key
                or command_record.get("status") != result["status"]
                or result["status"]
                not in STATUS_TRANSITIONS[result["previous_status"]]
            ):
                raise BuildError(
                    f"{path}.receipt no longer identifies its update"
                )
            if (
                alert_key in final_receipt_status
                and final_receipt_status[alert_key]
                != result["previous_status"]
            ):
                raise BuildError(
                    f"{path}.receipt breaks the status transition ledger"
                )
            final_receipt_status[alert_key] = result["status"]

    if created_alert_keys != set(manual_rows):
        raise BuildError(
            "every manual alert must have exactly one immutable create receipt"
        )
    for alert_key, expected_status in final_receipt_status.items():
        row = alert_rows[alert_key]
        current_status = (
            row[8] if alert_key in anomaly_rows else row[6]
        )
        if current_status != expected_status:
            raise BuildError(
                f"final receipt status for {alert_key} is "
                f"{expected_status!r}, but source is {current_status!r}"
            )


def sensor_records(source: dict[str, Any]) -> list[dict[str, Any]]:
    namespace = uuid.UUID(source["namespace"])
    epoch = parse_utc(source["epoch"])
    start = epoch - timedelta(minutes=INTERVAL_MINUTES * POINTS)
    records: list[dict[str, Any]] = []
    for sensor_key, type_key, mount, target in source["sensors"]:
        unit = SENSOR_TYPES[type_key][0]
        sensor_id = sensor_id_from_key(namespace, sensor_key)
        record: dict[str, Any] = {
            "sensor_key": sensor_key,
            "sensor_id": sensor_id,
            "sensor_code": sensor_key,
            "sensor_type": type_key,
            "unit": unit,
            "mount": mount,
            "interval_minutes": INTERVAL_MINUTES,
            "points": POINTS,
            "window_start": iso(start),
            "window_end": iso(epoch),
            "readings_url": f"readings/{sensor_id}.json",
            "status": "active",
        }
        if mount == "asset":
            asset_id, asset_name, account_id, account_name, product = source["assets"][target]
            record.update(
                asset_id=asset_id,
                asset_name=asset_name,
                account_id=account_id,
                account_name=account_name,
                product_name=product,
                site_label=None,
                crm_case=None,
            )
        else:
            account_id, account_name, site_label, equipment, ticket = source["sites"][target]
            record.update(
                asset_id=None,
                asset_name=equipment,
                account_id=account_id,
                account_name=account_name,
                product_name=None,
                site_label=site_label,
                crm_case=ticket,
            )
        records.append(record)
    return records


def anomaly_windows(
    source: dict[str, Any],
) -> dict[str, list[tuple[int, int, float]]]:
    windows: dict[str, list[tuple[int, int, float]]] = {}
    for (
        _alert_key,
        sensor_key,
        _type,
        _severity,
        _threshold,
        magnitude,
        start,
        end,
        _status,
        _title,
    ) in source["anomalies"]:
        windows.setdefault(sensor_key, []).append(
            (start, end, float(magnitude))
        )
    return windows


def reading_value(sensor: dict[str, Any], type_key: str, index: int,
                  windows: list[tuple[int, int, float]]) -> float:
    _unit, base, daily, weekly, jitter_amp, minimum, maximum = SENSOR_TYPES[type_key]
    minute_of_day = (index * INTERVAL_MINUTES) % 1440
    phase = int(sensor["sensor_id"][:8], 16) % 97 / 97.0 * 2.0 * math.pi
    value = base
    value += daily * math.sin(2.0 * math.pi * minute_of_day / 1440.0 + phase)
    value += weekly * math.cos(2.0 * math.pi * index / POINTS + phase / 2.0)
    value += jitter_amp * jitter(sensor["sensor_id"], index)
    for start, end, magnitude in windows:
        if start <= index <= end:
            progress = (index - start) / (end - start)
            value += magnitude * math.sin(math.pi * progress)
    return round(min(max(value, minimum), maximum), 2)


def series_records(source: dict[str, Any], sensors: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    epoch = parse_utc(source["epoch"])
    start = epoch - timedelta(minutes=INTERVAL_MINUTES * POINTS)
    windows = anomaly_windows(source)
    series: dict[str, dict[str, Any]] = {}
    for sensor in sensors:
        type_key = sensor["sensor_type"]
        sensor_windows = windows.get(sensor["sensor_key"], [])
        points = [
            {
                "t": iso(start + timedelta(minutes=INTERVAL_MINUTES * point_index)),
                "v": reading_value(sensor, type_key, point_index, sensor_windows),
            }
            for point_index in range(POINTS)
        ]
        series[sensor["sensor_id"]] = {
            "sensor_key": sensor["sensor_key"],
            "sensor_id": sensor["sensor_id"],
            "sensor_code": sensor["sensor_code"],
            "sensor_type": sensor["sensor_type"],
            "unit": sensor["unit"],
            "asset_id": sensor["asset_id"],
            "asset_name": sensor["asset_name"],
            "account_id": sensor["account_id"],
            "account_name": sensor["account_name"],
            "interval_minutes": INTERVAL_MINUTES,
            "points": points,
        }
    return series


def alert_records(
    source: dict[str, Any],
    sensors: list[dict[str, Any]],
    series: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    namespace = uuid.UUID(source["namespace"])
    epoch = parse_utc(source["epoch"])
    start = epoch - timedelta(minutes=INTERVAL_MINUTES * POINTS)
    alerts: list[dict[str, Any]] = []
    sensors_by_key = {
        sensor["sensor_key"]: sensor for sensor in sensors
    }
    for row in source["anomalies"]:
        (
            alert_key,
            sensor_key,
            alert_type,
            severity,
            threshold,
            _magnitude,
            window_start,
            window_end,
            status,
            title,
        ) = row
        sensor = sensors_by_key[sensor_key]
        window_points = series[sensor["sensor_id"]]["points"][window_start:window_end + 1]
        peak = max(point["v"] for point in window_points)
        alerts.append({
            "alert_key": alert_key,
            "alert_id": alert_id_from_key(namespace, alert_key),
            "alert_code": alert_key,
            "title": title,
            "alert_type": alert_type,
            "severity": severity,
            "status": status,
            "source": "seeded-anomaly",
            "sensor_id": sensor["sensor_id"],
            "sensor_code": sensor["sensor_code"],
            "unit": sensor["unit"],
            "threshold": float(threshold),
            "peak_value": peak,
            "window_start": iso(start + timedelta(minutes=INTERVAL_MINUTES * window_start)),
            "window_end": iso(start + timedelta(minutes=INTERVAL_MINUTES * window_end)),
            "asset_id": sensor["asset_id"],
            "asset_name": sensor["asset_name"],
            "account_id": sensor["account_id"],
            "account_name": sensor["account_name"],
            "crm_case": sensor["crm_case"],
            "created_on": iso(start + timedelta(minutes=INTERVAL_MINUTES * (window_end + 1))),
            "note": None,
        })
    for row in source["manual_alerts"]:
        (
            alert_key,
            sensor_key,
            alert_type,
            severity,
            threshold,
            note,
            status,
        ) = row
        sensor = sensors_by_key[sensor_key]
        alerts.append({
            "alert_key": alert_key,
            "alert_id": alert_id_from_key(namespace, alert_key),
            "alert_code": alert_key,
            "title": f"Manual observation on {sensor['sensor_code']}",
            "alert_type": alert_type,
            "severity": severity,
            "status": status,
            "source": "manual-observation",
            "sensor_id": sensor["sensor_id"],
            "sensor_code": sensor["sensor_code"],
            "unit": sensor["unit"],
            "threshold": float(threshold),
            "peak_value": None,
            "window_start": None,
            "window_end": None,
            "asset_id": sensor["asset_id"],
            "asset_name": sensor["asset_name"],
            "account_id": sensor["account_id"],
            "account_name": sensor["account_name"],
            "crm_case": sensor["crm_case"],
            "created_on": iso(epoch),
            "note": note,
        })
    # IDs and human-facing codes remain tied to authored source positions.
    # Feed order is a separate presentation contract: newest first, with the
    # immutable code as the deterministic tie-breaker.
    alerts.sort(
        key=lambda alert: (alert["created_on"], alert["alert_code"]),
        reverse=True,
    )
    return alerts


def write_command_schema() -> dict[str, Any]:
    common_properties = {
        "schema": {"const": WRITE_SCHEMA},
        "entity": {"const": "alerts"},
    }
    create_record = {
        "type": "object",
        "additionalProperties": False,
        "required": ["alert_type"],
        "properties": {
            "sensor_code": {
                "type": "string",
                "pattern": r"^TEL-[0-9]{4}$",
            },
            "sensor_id": {
                "type": "string",
                "pattern": GUID_PATTERN.pattern,
            },
            "alert_type": {
                "type": "string",
                "pattern": r"^[a-z][a-z0-9_]{2,39}$",
            },
            "severity": {"enum": list(SEVERITIES), "default": "warning"},
            "threshold": {
                "type": "number",
                "minimum": THRESHOLD_MIN,
                "maximum": THRESHOLD_MAX,
                "default": 0.0,
            },
            "note": {
                "type": "string",
                "minLength": 2,
                "maxLength": 400,
                "pattern": (
                    r"^[A-Za-z0-9](?:"
                    r"[A-Za-z0-9 .,;:'\"!?%/()\-]{0,398}"
                    r"[A-Za-z0-9.,;:'\"!?%/()\-])$"
                ),
                "default": "Manual operator observation.",
            },
        },
        "oneOf": [
            {"required": ["sensor_code"]},
            {"required": ["sensor_id"]},
        ],
    }
    update_record = {
        "type": "object",
        "additionalProperties": False,
        "required": ["alert_code", "status"],
        "properties": {
            "alert_code": {
                "type": "string",
                "pattern": r"^ALT-[0-9]{6}$",
            },
            "status": {"enum": list(UPDATE_STATUSES)},
        },
    }

    def operation_schema(
        operation: str,
        record_schema: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["schema", "operation", "entity", "record"],
            "properties": {
                **common_properties,
                "operation": {"const": operation},
                "record": record_schema,
            },
        }

    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": (
            f"{DISTRIBUTION_BASE}api/v1/schemas/write-command.json"
        ),
        "title": "Static Telemetry write command",
        "description": (
            "The complete command accepted in one approved GitHub Issue "
            "JSON fence."
        ),
        "oneOf": [
            operation_schema("create", create_record),
            operation_schema("update", update_record),
        ],
    }


def write_receipt_schema() -> dict[str, Any]:
    create_result = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "alert_key",
            "alert_code",
            "alert_id",
            "sensor_key",
            "sensor_code",
            "status",
        ],
        "properties": {
            "alert_key": {
                "type": "string",
                "pattern": r"^ALT-[0-9]{6}$",
            },
            "alert_code": {
                "type": "string",
                "pattern": r"^ALT-[0-9]{6}$",
            },
            "alert_id": {
                "type": "string",
                "pattern": GUID_PATTERN.pattern,
            },
            "sensor_code": {
                "type": "string",
                "pattern": r"^TEL-[0-9]{4}$",
            },
            "sensor_key": {
                "type": "string",
                "pattern": r"^TEL-[0-9]{4}$",
            },
            "status": {"const": "active"},
        },
    }
    update_result = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "alert_key",
            "alert_code",
            "previous_status",
            "status",
            "changed",
        ],
        "properties": {
            "alert_key": {
                "type": "string",
                "pattern": r"^ALT-[0-9]{6}$",
            },
            "alert_code": {
                "type": "string",
                "pattern": r"^ALT-[0-9]{6}$",
            },
            "previous_status": {"enum": list(ALERT_STATUSES)},
            "status": {"enum": list(UPDATE_STATUSES)},
            "changed": {
                "type": "array",
                "prefixItems": [{"const": "status"}],
                "items": False,
                "minItems": 1,
                "maxItems": 1,
            },
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": (
            f"{DISTRIBUTION_BASE}api/v1/schemas/write-receipt.json"
        ),
        "title": "Static Telemetry write receipt",
        "type": "object",
        "additionalProperties": False,
        "$defs": {
            "createResult": create_result,
            "updateResult": update_result,
        },
        "allOf": [
            {
                "if": {
                    "properties": {
                        "operation": {"const": "create"},
                    }
                },
                "then": {
                    "properties": {
                        "result": {"$ref": "#/$defs/createResult"},
                    }
                },
                "else": {
                    "properties": {
                        "result": {"$ref": "#/$defs/updateResult"},
                    }
                },
            },
            {
                "oneOf": [
                    {
                        "properties": {
                            "changed": {"const": True},
                            "replayed": {"const": False},
                        }
                    },
                    {
                        "properties": {
                            "changed": {"const": False},
                            "replayed": {"const": True},
                        }
                    },
                ]
            },
        ],
        "required": [
            "schema",
            "ok",
            "receipt_id",
            "repository_id",
            "repository_node_id",
            "issue_node_id",
            "issue_number",
            "command_sha256",
            "operation",
            "entity",
            "changed",
            "replayed",
            "result",
            "read_url",
        ],
        "properties": {
            "schema": {"const": RECEIPT_SCHEMA},
            "ok": {"const": True},
            "receipt_id": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
            },
            "repository_id": {
                "const": REPOSITORY_ID,
            },
            "repository_node_id": {
                "const": REPOSITORY_NODE_ID,
            },
            "issue_node_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "pattern": r"^[A-Za-z0-9_+=/\-]+$",
            },
            "issue_number": {"type": "integer", "minimum": 1},
            "command_sha256": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
            },
            "operation": {"enum": ["create", "update"]},
            "entity": {"const": "alerts"},
            "changed": {"type": "boolean"},
            "replayed": {"type": "boolean"},
            "result": {"type": "object"},
            "read_url": {"type": "string", "format": "uri"},
        },
    }


def write_rejection_schema() -> dict[str, Any]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": (
            f"{DISTRIBUTION_BASE}api/v1/schemas/write-rejection.json"
        ),
        "title": "Static Telemetry write rejection",
        "type": "object",
        "additionalProperties": False,
        "required": ["schema", "ok", "error"],
        "properties": {
            "schema": {"const": REJECTION_SCHEMA},
            "ok": {"const": False},
            "repository_id": {"const": REPOSITORY_ID},
            "repository_node_id": {"const": REPOSITORY_NODE_ID},
            "issue_node_id": {
                "type": "string",
                "minLength": 1,
                "maxLength": 100,
                "pattern": r"^[A-Za-z0-9_+=/\-]+$",
            },
            "issue_number": {"type": "integer", "minimum": 1},
            "command_sha256": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
            },
            "error": {
                "type": "object",
                "additionalProperties": False,
                "required": ["code", "message"],
                "properties": {
                    "code": {
                        "type": "string",
                        "pattern": r"^[a-z][a-z0-9_]{1,63}$",
                    },
                    "message": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 500,
                    },
                    "details": {"type": "object"},
                },
            },
        },
    }


def schema_documents() -> dict[str, dict[str, Any]]:
    return {
        "write-command.json": write_command_schema(),
        "write-receipt.json": write_receipt_schema(),
        "write-rejection.json": write_rejection_schema(),
    }


REGISTRY_SCHEMA_FILENAME = "static-simulator-registry-1.0.schema.json"


def static_registry_schema() -> dict[str, Any]:
    safe_path = {
        "type": "string",
        "minLength": 1,
        "pattern": r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$)).+$",
    }
    file_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "path",
            "sourcePath",
            "bytes",
            "count",
            "sha256",
            "semanticMediaType",
            "pagesMediaType",
            "rawMediaType",
            "pagesUrl",
            "rawUrl",
        ],
        "properties": {
            "path": safe_path,
            "sourcePath": safe_path,
            "bytes": {"type": "integer", "minimum": 0},
            "count": {
                "oneOf": [
                    {"type": "integer", "minimum": 0},
                    {"type": "null"},
                ]
            },
            "sha256": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
            },
            "semanticMediaType": {"type": "string", "minLength": 1},
            "pagesMediaType": {"type": "string", "minLength": 1},
            "rawMediaType": {"type": "string", "minLength": 1},
            "pagesUrl": {"type": "string", "format": "uri"},
            "rawUrl": {"type": "string", "format": "uri"},
        },
    }
    contract_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["name", "version", "kind", "path", "sha256"],
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "version": {"type": "string", "minLength": 1},
            "kind": {"type": "string", "minLength": 1},
            "path": safe_path,
            "sha256": {
                "type": "string",
                "pattern": r"^[0-9a-f]{64}$",
            },
        },
    }
    join_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "name",
            "sourceCollection",
            "sourceField",
            "targetRepository",
            "targetCollection",
            "targetField",
            "targetUrl",
            "cardinality",
            "description",
        ],
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "sourceCollection": {"type": "string", "minLength": 1},
            "sourceField": {"type": "string", "minLength": 1},
            "targetRepository": {"type": "string", "minLength": 1},
            "targetCollection": {"type": "string", "minLength": 1},
            "targetField": {"type": "string", "minLength": 1},
            "targetUrl": {"type": "string", "format": "uri"},
            "cardinality": {"type": "string", "minLength": 1},
            "description": {"type": "string", "minLength": 1},
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "$schema",
            "schema",
            "profile",
            "name",
            "revision",
            "epoch",
            "synthetic",
            "license",
            "bases",
            "mediaTypes",
            "files",
            "contracts",
            "joins",
            "extensions",
        ],
        "properties": {
            "$schema": {"type": "string", "format": "uri-reference"},
            "schema": {"const": REGISTRY_SCHEMA},
            "profile": {
                "type": "string",
                "pattern": r"^static-[a-z0-9-]+/1\.0$",
            },
            "name": {"type": "string", "minLength": 1},
            "revision": {
                "oneOf": [
                    {"type": "integer", "minimum": 1},
                    {"type": "string", "minLength": 1},
                ]
            },
            "epoch": {
                "type": "string",
                "format": "date-time",
            },
            "synthetic": {"const": True},
            "license": {
                "type": "object",
                "additionalProperties": False,
                "required": ["spdx", "path"],
                "properties": {
                    "spdx": {"const": "MIT"},
                    "path": safe_path,
                },
            },
            "bases": {
                "type": "object",
                "additionalProperties": False,
                "required": ["repository", "pages", "raw", "api"],
                "properties": {
                    "repository": {"type": "string", "format": "uri"},
                    "pages": {"type": "string", "format": "uri"},
                    "raw": {"type": "string", "format": "uri"},
                    "api": {"type": "string", "format": "uri"},
                },
            },
            "mediaTypes": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "semanticJson",
                    "pagesJson",
                    "rawJson",
                    "semanticSchema",
                ],
                "properties": {
                    "semanticJson": {
                        "type": "string",
                        "minLength": 1,
                    },
                    "pagesJson": {
                        "type": "string",
                        "minLength": 1,
                    },
                    "rawJson": {
                        "type": "string",
                        "minLength": 1,
                    },
                    "semanticSchema": {
                        "type": "string",
                        "minLength": 1,
                    },
                },
            },
            "files": {
                "type": "array",
                "items": file_schema,
            },
            "contracts": {
                "type": "array",
                "items": contract_schema,
            },
            "joins": {
                "type": "array",
                "items": join_schema,
            },
            "extensions": {
                "type": "object",
                "additionalProperties": True,
            },
        },
        "title": "Static simulator registry 1.0",
    }


def registry_document(
    source: dict[str, Any],
    published_outputs: dict[str, bytes],
    counts: dict[str, int],
) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    revision_material: list[str] = []
    for relpath in sorted(published_outputs):
        if relpath == f"site/{REGISTRY_SCHEMA_FILENAME}":
            continue
        payload = published_outputs[relpath]
        digest = hashlib.sha256(payload).hexdigest()
        if relpath == REGISTRY_SCHEMA_FILENAME:
            distribution_path = relpath
            source_path = relpath
        else:
            distribution_path = str(Path(relpath).relative_to("site"))
            source_path = relpath
        count = counts[relpath]
        is_schema = (
            "/schemas/" in relpath
            or relpath == REGISTRY_SCHEMA_FILENAME
        )
        files.append(
            {
                "path": distribution_path,
                "sourcePath": source_path,
                "bytes": len(payload),
                "count": count,
                "sha256": digest,
                "semanticMediaType": (
                    SEMANTIC_SCHEMA if is_schema else SEMANTIC_JSON
                ),
                "pagesMediaType": PAGES_JSON,
                "rawMediaType": RAW_JSON,
                "pagesUrl": f"{DISTRIBUTION_BASE}{distribution_path}",
                "rawUrl": f"{RAW_BASE}{source_path}",
            }
        )
        revision_material.append(
            f"{distribution_path}\0{count}\0{digest}\n"
        )
    revision = hashlib.sha256(
        "".join(revision_material).encode("utf-8")
    ).hexdigest()

    hashes = {entry["path"]: entry["sha256"] for entry in files}
    contract_specs = [
        (
            "static-simulator-registry",
            "1.0",
            REGISTRY_SCHEMA_FILENAME,
        ),
        (
            "telemetry-write",
            "1.0",
            "api/v1/schemas/write-command.json",
        ),
        (
            "telemetry-write-receipt",
            "1.0",
            "api/v1/schemas/write-receipt.json",
        ),
        (
            "telemetry-write-rejection",
            "1.0",
            "api/v1/schemas/write-rejection.json",
        ),
    ]
    return {
        "$schema": f"{DISTRIBUTION_BASE}{REGISTRY_SCHEMA_FILENAME}",
        "schema": REGISTRY_SCHEMA,
        "profile": REGISTRY_PROFILE,
        "name": "Static Telemetry",
        "revision": f"sha256:{revision}",
        "epoch": source["epoch"],
        "synthetic": True,
        "license": {"spdx": "MIT", "path": "LICENSE"},
        "bases": {
            "repository": REPOSITORY_URL,
            "pages": DISTRIBUTION_BASE,
            "raw": RAW_BASE,
            "api": f"{DISTRIBUTION_BASE}api/v1/",
        },
        "mediaTypes": {
            "semanticJson": SEMANTIC_JSON,
            "pagesJson": PAGES_JSON,
            "rawJson": RAW_JSON,
            "semanticSchema": SEMANTIC_SCHEMA,
        },
        "files": files,
        "contracts": [
            {
                "name": name,
                "version": version,
                "kind": "json-schema",
                "path": path,
                "sha256": hashes[path],
            }
            for name, version, path in contract_specs
        ],
        "joins": [
            {
                "name": "dynamics365-customer-asset",
                "sourceCollection": "api/v1/sensors.json",
                "sourceField": "asset_id",
                "targetRepository": "kody-w/static-dynamics-365",
                "targetCollection": (
                    "api/data/v9.2/msdyn_customerassets.json"
                ),
                "targetField": "msdyn_customerassetid",
                "targetUrl": (
                    f"{source['tenant']['crm'].rstrip('/')}/"
                    "msdyn_customerassets.json"
                ),
                "cardinality": "many-to-one",
                "description": (
                    "Asset-mounted sensors join to synthetic customer assets."
                ),
            },
            {
                "name": "dynamics365-account",
                "sourceCollection": "api/v1/sensors.json",
                "sourceField": "account_id",
                "targetRepository": "kody-w/static-dynamics-365",
                "targetCollection": "api/data/v9.2/accounts.json",
                "targetField": "accountid",
                "targetUrl": (
                    f"{source['tenant']['crm'].rstrip('/')}/accounts.json"
                ),
                "cardinality": "many-to-one",
                "description": (
                    "All sensors join to synthetic Dynamics 365 accounts."
                ),
            },
        ],
        "extensions": {
            "cadence": {
                "intervalMinutes": INTERVAL_MINUTES,
                "points": POINTS,
                "days": WINDOW_DAYS,
            },
            "manualAlertCodeStart": (
                f"ALT-{MANUAL_ALERT_CODE_START:06d}"
            ),
            "readSchema": READ_SCHEMA,
            "repositoryIdentity": {
                "id": REPOSITORY_ID,
                "nodeId": REPOSITORY_NODE_ID,
            },
        },
    }


def build_outputs(source: dict[str, Any]) -> dict[str, bytes]:
    validate_source(source)
    sensors = sensor_records(source)
    series = series_records(source, sensors)
    alerts = alert_records(source, sensors, series)
    outputs: dict[str, bytes] = {}
    counts: dict[str, int] = {}

    def emit(relpath: str, payload: Any, count: int) -> None:
        outputs[relpath] = canonical_json(payload).encode("utf-8")
        counts[relpath] = count

    emit(
        str(API_REL / "sensors.json"),
        {"count": len(sensors), "value": sensors},
        len(sensors),
    )
    emit(
        str(API_REL / "alerts.json"),
        {"count": len(alerts), "value": alerts},
        len(alerts),
    )
    for sensor_id, payload in series.items():
        emit(
            str(API_REL / "readings" / f"{sensor_id}.json"),
            payload,
            len(payload["points"]),
        )
    for filename, payload in schema_documents().items():
        emit(str(API_REL / "schemas" / filename), payload, 1)

    shared_schema_payload = canonical_json(
        static_registry_schema()
    ).encode("utf-8")
    outputs[REGISTRY_SCHEMA_FILENAME] = shared_schema_payload
    counts[REGISTRY_SCHEMA_FILENAME] = 1
    site_schema_path = str(Path("site") / REGISTRY_SCHEMA_FILENAME)
    outputs[site_schema_path] = shared_schema_payload
    counts[site_schema_path] = 1

    registry = registry_document(source, outputs, counts)
    registry_payload = canonical_json(registry).encode("utf-8")
    outputs["registry.json"] = registry_payload
    outputs[str(Path("site") / "registry.json")] = registry_payload
    return outputs


def write_outputs(outputs: dict[str, bytes], root: Path) -> None:
    expected = set(outputs)
    published_root = root / PUBLISHED_JSON_REL
    stale_candidates = list(published_root.rglob("*.json"))
    stale_candidates.extend(
        root.glob("static-simulator-registry-*.schema.json")
    )
    for stale in stale_candidates:
        if str(stale.relative_to(root)) not in expected:
            stale.unlink()
    if published_root.exists():
        for directory in sorted(
            (path for path in published_root.rglob("*") if path.is_dir()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            try:
                directory.rmdir()
            except OSError:
                pass
    for relpath, payload in outputs.items():
        target = root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)


def check_outputs(outputs: dict[str, bytes], root: Path = ROOT) -> int:
    failures = []
    for relpath, payload in outputs.items():
        target = root / relpath
        if not target.exists():
            failures.append(f"missing: {relpath}")
        elif target.read_bytes() != payload:
            failures.append(f"differs: {relpath}")
    committed = {
        str(path.relative_to(root))
        for path in (root / PUBLISHED_JSON_REL).rglob("*.json")
    }
    committed.update(
        str(path.relative_to(root))
        for path in root.glob(
            "static-simulator-registry-*.schema.json"
        )
    )
    for extra in sorted(committed - set(outputs)):
        failures.append(f"unexpected committed file: {extra}")
    if failures:
        for line in failures:
            print(f"check failed — {line}", file=sys.stderr)
        return 1
    print(f"verified {len(outputs)} deterministic generated files")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true",
                        help="verify committed outputs match a fresh build")
    args = parser.parse_args()
    source = load_source()
    outputs = build_outputs(source)
    if args.check:
        return check_outputs(outputs)
    write_outputs(outputs, ROOT)
    print(
        f"wrote {len(outputs)} generated JSON files "
        "(published API plus root/site registries)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
