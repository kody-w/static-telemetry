#!/usr/bin/env python3
"""Build deterministic static industrial-telemetry fixtures using only Python stdlib.

data/source.json (compact authored truth) expands into read-only JSON under
site/api/v1/: a sensor registry, an alert feed, and one 7-day 15-minute time
series per sensor. Every identifier is UUIDv5(namespace,
"static-telemetry/<entity>/<index>"), every timestamp derives from the fixed
epoch, and every reading value is a pure function of (sensor_id, point index)
via sin/cos waves plus a SHA-256 keyed jitter — no wall clock, no randomness.

Sensors map onto the live Static Dynamics 365 tenant: asset-mounted sensors
carry the real msdyn_customerassetid + asset name from that registry, and
site sensors carry the real accountid + CRM case ticket, so agents can join
telemetry <-> CRM asset <-> work order across both static APIs.

Usage:
  python3 build.py           # regenerate site/api/v1/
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

ROOT = Path(__file__).resolve().parent
SOURCE_PATH = ROOT / "data" / "source.json"
API_REL = Path("site") / "api" / "v1"

REPO_SLUG = "static-telemetry"
INTERVAL_MINUTES = 15
POINTS = 7 * 24 * 60 // INTERVAL_MINUTES  # 672 — seven days of 15-minute points

# Rules-as-data: every sensor type is (unit, base, daily amplitude,
# weekly amplitude, jitter amplitude, clamp minimum, clamp maximum).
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
SEVERITIES = ("info", "warning", "critical")
ALERT_STATUSES = ("active", "acknowledged", "closed")
UTC_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$"
)
GUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)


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


def record_guid(namespace: uuid.UUID, entity: str, index: int | str) -> str:
    return str(uuid.uuid5(namespace, f"{REPO_SLUG}/{entity}/{index}"))


def jitter(sensor_id: str, index: int) -> float:
    """Deterministic pseudo-noise in [-1, 1] from SHA-256 of (sensor_id, index)."""
    seed = hashlib.sha256(f"{sensor_id}/{index}".encode("utf-8")).hexdigest()
    return (int(seed[:8], 16) / 0xFFFFFFFF) * 2.0 - 1.0


def load_source() -> dict[str, Any]:
    with SOURCE_PATH.open("r", encoding="utf-8") as handle:
        return json.load(handle)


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


def validate_source(source: dict[str, Any]) -> None:
    expected = {
        "epoch", "namespace", "tenant", "assets", "sites",
        "sensors", "anomalies", "manual_alerts",
    }
    if not isinstance(source, dict) or set(source) != expected:
        raise BuildError("source fields do not match the source contract")
    epoch = parse_utc(source["epoch"])
    if iso(epoch) != source["epoch"]:
        raise BuildError("epoch must be canonical UTC with millisecond precision")
    namespace = require_string(source["namespace"], "source.namespace", maximum=36)
    if str(uuid.UUID(namespace)) != namespace:
        raise BuildError("namespace must be a canonical lowercase UUID")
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
        if not re.fullmatch(r"CAS-\d{6}", row[4]):
            raise BuildError(f"source.sites[{index}][4] must be a CAS-xxxxxx ticket")

    covered_targets: set[tuple[str, int]] = set()
    for index, row in enumerate(source["sensors"]):
        if not isinstance(row, list) or len(row) != 3:
            raise BuildError(f"sensor source row {index} is malformed")
        type_key, mount, target = row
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

    for index, row in enumerate(source["anomalies"]):
        if not isinstance(row, list) or len(row) != 9:
            raise BuildError(f"anomaly source row {index} is malformed")
        sensor_index, alert_type, severity, threshold, magnitude, start, end, status, title = row
        if type(sensor_index) is not int or not 0 <= sensor_index < len(source["sensors"]):
            raise BuildError(f"anomaly {index} sensor index out of range")
        require_string(alert_type, f"source.anomalies[{index}][1]")
        if severity not in SEVERITIES:
            raise BuildError(f"anomaly {index} severity must be one of {SEVERITIES}")
        if not isinstance(threshold, (int, float)) or not isinstance(magnitude, (int, float)):
            raise BuildError(f"anomaly {index} threshold and magnitude must be numbers")
        if magnitude <= 0:
            raise BuildError(f"anomaly {index} magnitude must be positive")
        if type(start) is not int or type(end) is not int or not 0 <= start < end < POINTS:
            raise BuildError(f"anomaly {index} window must satisfy 0 <= start < end < {POINTS}")
        if status not in ALERT_STATUSES:
            raise BuildError(f"anomaly {index} status must be one of {ALERT_STATUSES}")
        require_string(title, f"source.anomalies[{index}][8]")

    for index, row in enumerate(source["manual_alerts"]):
        if not isinstance(row, list) or len(row) != 6:
            raise BuildError(f"manual alert source row {index} is malformed")
        sensor_index, alert_type, severity, threshold, note, status = row
        if type(sensor_index) is not int or not 0 <= sensor_index < len(source["sensors"]):
            raise BuildError(f"manual alert {index} sensor index out of range")
        require_string(alert_type, f"source.manual_alerts[{index}][1]")
        if severity not in SEVERITIES:
            raise BuildError(f"manual alert {index} severity must be one of {SEVERITIES}")
        if not isinstance(threshold, (int, float)):
            raise BuildError(f"manual alert {index} threshold must be a number")
        require_string(note, f"source.manual_alerts[{index}][4]", maximum=400)
        if status not in ALERT_STATUSES:
            raise BuildError(f"manual alert {index} status must be one of {ALERT_STATUSES}")


def sensor_records(source: dict[str, Any]) -> list[dict[str, Any]]:
    namespace = uuid.UUID(source["namespace"])
    epoch = parse_utc(source["epoch"])
    start = epoch - timedelta(minutes=INTERVAL_MINUTES * POINTS)
    records: list[dict[str, Any]] = []
    for index, (type_key, mount, target) in enumerate(source["sensors"]):
        unit = SENSOR_TYPES[type_key][0]
        sensor_id = record_guid(namespace, "sensors", index)
        record: dict[str, Any] = {
            "sensor_id": sensor_id,
            "sensor_code": f"TEL-{1 + index:04d}",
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


def anomaly_windows(source: dict[str, Any]) -> dict[int, list[tuple[int, int, float]]]:
    windows: dict[int, list[tuple[int, int, float]]] = {}
    for sensor_index, _t, _s, _th, magnitude, start, end, _st, _ti in source["anomalies"]:
        windows.setdefault(sensor_index, []).append((start, end, float(magnitude)))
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
    for index, sensor in enumerate(sensors):
        type_key = source["sensors"][index][0]
        sensor_windows = windows.get(index, [])
        points = [
            {
                "t": iso(start + timedelta(minutes=INTERVAL_MINUTES * point_index)),
                "v": reading_value(sensor, type_key, point_index, sensor_windows),
            }
            for point_index in range(POINTS)
        ]
        series[sensor["sensor_id"]] = {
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
    for index, row in enumerate(source["anomalies"]):
        sensor_index, alert_type, severity, threshold, _magnitude, window_start, window_end, status, title = row
        sensor = sensors[sensor_index]
        window_points = series[sensor["sensor_id"]]["points"][window_start:window_end + 1]
        peak = max(point["v"] for point in window_points)
        alerts.append({
            "alert_id": record_guid(namespace, "alerts", index),
            "alert_code": f"ALT-{260100 + index:06d}",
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
    offset = len(source["anomalies"])
    for index, row in enumerate(source["manual_alerts"]):
        sensor_index, alert_type, severity, threshold, note, status = row
        sensor = sensors[sensor_index]
        alerts.append({
            "alert_id": record_guid(namespace, "alerts", offset + index),
            "alert_code": f"ALT-{260100 + offset + index:06d}",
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
    return alerts


def build_outputs(source: dict[str, Any]) -> dict[str, bytes]:
    validate_source(source)
    sensors = sensor_records(source)
    series = series_records(source, sensors)
    alerts = alert_records(source, sensors, series)
    outputs: dict[str, bytes] = {}

    def emit(relpath: str, payload: Any) -> None:
        outputs[relpath] = canonical_json(payload).encode("utf-8")

    emit(str(API_REL / "sensors.json"), {"count": len(sensors), "value": sensors})
    emit(str(API_REL / "alerts.json"), {"count": len(alerts), "value": alerts})
    for sensor_id, payload in series.items():
        emit(str(API_REL / "readings" / f"{sensor_id}.json"), payload)
    return outputs


def write_outputs(outputs: dict[str, bytes], root: Path) -> None:
    readings_dir = root / API_REL / "readings"
    readings_dir.mkdir(parents=True, exist_ok=True)
    expected = set(outputs)
    for stale in readings_dir.glob("*.json"):
        if str(stale.relative_to(root)) not in expected:
            stale.unlink()
    for relpath, payload in outputs.items():
        target = root / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)


def check_outputs(outputs: dict[str, bytes]) -> int:
    failures = []
    for relpath, payload in outputs.items():
        target = ROOT / relpath
        if not target.exists():
            failures.append(f"missing: {relpath}")
        elif target.read_bytes() != payload:
            failures.append(f"differs: {relpath}")
    committed = {
        str(path.relative_to(ROOT))
        for path in (ROOT / API_REL / "readings").glob("*.json")
    }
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
    print(f"wrote {len(outputs)} generated files under {API_REL}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
