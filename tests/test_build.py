"""Contract tests for the deterministic telemetry build (stdlib unittest)."""

from __future__ import annotations

import contextlib
import copy
import errno
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("telemetry_build", ROOT / "build.py")
assert SPEC and SPEC.loader
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)

PROCESSOR_SPEC = importlib.util.spec_from_file_location(
    "write_processor",
    ROOT / "scripts" / "process_write_issue.py",
)
assert PROCESSOR_SPEC and PROCESSOR_SPEC.loader
processor = importlib.util.module_from_spec(PROCESSOR_SPEC)
PROCESSOR_SPEC.loader.exec_module(processor)

API = ROOT / "site" / "api" / "v1"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def issue_identity(number: int) -> dict:
    return {
        "repository_id": processor.REPOSITORY_ID,
        "repository_node_id": processor.REPOSITORY_NODE_ID,
        "issue_node_id": f"I_TEST_{number}",
        "issue_number": number,
    }


class BuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = build.load_source()
        cls.namespace = uuid.UUID(cls.source["namespace"])
        cls.sensors = read_json(API / "sensors.json")
        cls.alerts = read_json(API / "alerts.json")
        cls.readings = {
            path.stem: read_json(path)
            for path in sorted((API / "readings").glob("*.json"))
        }

    def test_two_builds_are_byte_identical(self) -> None:
        first = build.build_outputs(self.source)
        second = build.build_outputs(build.load_source())
        self.assertEqual(first, second)
        for payload in first.values():
            self.assertTrue(payload.endswith(b"\n"))

    def test_check_matches_every_committed_output(self) -> None:
        result = subprocess.run(
            [sys.executable, "build.py", "--check"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = len(build.build_outputs(build.load_source()))
        self.assertIn(f"verified {expected} deterministic generated files", result.stdout)

    def test_counts_derive_from_source(self) -> None:
        # Never hardcoded volumes: counts follow the authored source, so
        # Write API commits keep these invariants meaningful.
        self.assertEqual(self.sensors["count"], len(self.source["sensors"]))
        self.assertEqual(self.sensors["count"], len(self.sensors["value"]))
        expected_alerts = len(self.source["anomalies"]) + len(self.source["manual_alerts"])
        self.assertEqual(self.alerts["count"], expected_alerts)
        self.assertEqual(self.alerts["count"], len(self.alerts["value"]))
        self.assertEqual(len(self.readings), len(self.source["sensors"]))
        for series in self.readings.values():
            self.assertEqual(len(series["points"]), build.POINTS)
            self.assertEqual(series["interval_minutes"], build.INTERVAL_MINUTES)

    def test_every_id_is_re_derivable_via_uuid5(self) -> None:
        for sensor in self.sensors["value"]:
            self.assertEqual(sensor["sensor_key"], sensor["sensor_code"])
            self.assertEqual(
                sensor["sensor_id"],
                build.sensor_id_from_key(
                    self.namespace, sensor["sensor_key"]
                ),
            )
        for alert in self.alerts["value"]:
            self.assertEqual(alert["alert_key"], alert["alert_code"])
            self.assertEqual(
                alert["alert_id"],
                build.alert_id_from_key(
                    self.namespace, alert["alert_key"]
                ),
            )

    def test_alert_feed_is_newest_first_without_changing_identity(self) -> None:
        alerts = self.alerts["value"]
        ordering = [
            (alert["created_on"], alert["alert_code"])
            for alert in alerts
        ]
        self.assertEqual(ordering, sorted(ordering, reverse=True))
        for alert in alerts:
            self.assertEqual(
                alert["alert_id"],
                build.alert_id_from_key(
                    self.namespace, alert["alert_key"]
                ),
            )

    def test_pinned_identifier_vector(self) -> None:
        # Pins the UUIDv5 recipe itself — if the namespace or name format
        # drifts, this catches it even though both sides use uuid5.
        self.assertEqual(
            self.sensors["value"][0]["sensor_id"],
            "bf005fba-4623-5bf4-8217-d5a0419f439c",
        )

    def test_authored_keys_survive_reorder_and_insertion(self) -> None:
        source = copy.deepcopy(self.source)
        with tempfile.TemporaryDirectory(
            prefix=".test-static-telemetry-",
            dir=ROOT,
        ) as directory:
            source_path = Path(directory) / "source.json"
            source_path.write_text(
                json.dumps(source, indent=2) + "\n",
                encoding="utf-8",
            )
            for number, sensor_code in ((7001, "TEL-0001"), (7002, "TEL-0002")):
                processor.process(
                    {
                        "schema": "telemetry-write/1.0",
                        "operation": "create",
                        "entity": "alerts",
                        "record": {
                            "sensor_code": sensor_code,
                            "alert_type": "identity_probe",
                            "note": f"Synthetic identity probe {number}.",
                        },
                    },
                    issue_identity(number),
                    source_path,
                )
            authored = processor.load_json(source_path)

        baseline = build.build_outputs(authored)
        baseline_sensors = {
            row["sensor_key"]: (row["sensor_id"], row["sensor_code"])
            for row in json.loads(
                baseline["site/api/v1/sensors.json"]
            )["value"]
        }
        baseline_alerts = {
            row["alert_key"]: (row["alert_id"], row["alert_code"])
            for row in json.loads(
                baseline["site/api/v1/alerts.json"]
            )["value"]
        }

        reordered = copy.deepcopy(authored)
        reordered["sensors"].reverse()
        reordered["anomalies"].reverse()
        reordered["manual_alerts"].reverse()
        reordered["sensors"].insert(
            1,
            ["TEL-0099", "vibration", "asset", 0],
        )
        reordered["anomalies"].insert(
            1,
            [
                "ALT-260999",
                "TEL-0099",
                "identity_probe",
                "info",
                50.0,
                1.0,
                10,
                12,
                "active",
                "Synthetic insertion stability probe",
            ],
        )
        changed = build.build_outputs(reordered)
        changed_sensors = {
            row["sensor_key"]: (row["sensor_id"], row["sensor_code"])
            for row in json.loads(
                changed["site/api/v1/sensors.json"]
            )["value"]
        }
        changed_alerts = {
            row["alert_key"]: (row["alert_id"], row["alert_code"])
            for row in json.loads(
                changed["site/api/v1/alerts.json"]
            )["value"]
        }
        for key, identity in baseline_sensors.items():
            self.assertEqual(changed_sensors[key], identity)
        for key, identity in baseline_alerts.items():
            self.assertEqual(changed_alerts[key], identity)
        self.assertEqual(
            {
                key
                for key in baseline_alerts
                if key.startswith("ALT-9")
            },
            {"ALT-900001", "ALT-900002"},
        )

    def test_seeded_authored_keys_are_pinned_and_unique(self) -> None:
        sensor_keys = [row[0] for row in self.source["sensors"]]
        anomaly_keys = [row[0] for row in self.source["anomalies"]]
        manual_keys = [row[0] for row in self.source["manual_alerts"]]
        self.assertEqual(
            sensor_keys,
            [f"TEL-{number:04d}" for number in range(1, 22)],
        )
        self.assertEqual(
            anomaly_keys,
            ["ALT-260100", "ALT-260101", "ALT-260102"],
        )
        self.assertEqual(
            len(set(sensor_keys)),
            len(sensor_keys),
        )
        self.assertEqual(
            len(set(anomaly_keys + manual_keys)),
            len(anomaly_keys) + len(manual_keys),
        )

    def test_cross_references_resolve(self) -> None:
        asset_rows = {row[0]: row for row in self.source["assets"]}
        site_accounts = {row[0]: row for row in self.source["sites"]}
        sensor_ids = set()
        for sensor in self.sensors["value"]:
            sensor_ids.add(sensor["sensor_id"])
            if sensor["mount"] == "asset":
                row = asset_rows[sensor["asset_id"]]
                self.assertEqual(sensor["asset_name"], row[1])
                self.assertEqual(sensor["account_id"], row[2])
                self.assertEqual(sensor["account_name"], row[3])
                self.assertIsNone(sensor["crm_case"])
            else:
                self.assertIsNone(sensor["asset_id"])
                row = site_accounts[sensor["account_id"]]
                self.assertEqual(sensor["account_name"], row[1])
                self.assertEqual(sensor["site_label"], row[2])
                self.assertEqual(sensor["crm_case"], row[4])
        for alert in self.alerts["value"]:
            self.assertIn(alert["sensor_id"], sensor_ids)
        for sensor in self.sensors["value"]:
            self.assertIn(sensor["sensor_id"], self.readings)
            series = self.readings[sensor["sensor_id"]]
            self.assertEqual(series["sensor_id"], sensor["sensor_id"])
            self.assertEqual(series["unit"], sensor["unit"])
            self.assertEqual(sensor["readings_url"], f"readings/{sensor['sensor_id']}.json")

    def test_all_18_companion_crm_assets_have_a_sensor(self) -> None:
        covered = {
            sensor["asset_id"]
            for sensor in self.sensors["value"]
            if sensor["asset_id"] is not None
        }
        self.assertEqual(covered, {row[0] for row in self.source["assets"]})
        self.assertEqual(len(self.source["assets"]), 18)

    def test_timestamps_derive_from_the_fixed_epoch(self) -> None:
        self.assertEqual(build.INTERVAL_MINUTES, 15)
        self.assertEqual(build.POINTS, 672)
        self.assertEqual(build.WINDOW_DAYS, 7)
        self.assertEqual(
            build.POINTS * build.INTERVAL_MINUTES,
            build.WINDOW_DAYS * 24 * 60,
        )
        epoch = datetime.fromisoformat(self.source["epoch"].replace("Z", "+00:00"))
        start = epoch - timedelta(minutes=build.INTERVAL_MINUTES * build.POINTS)
        step = timedelta(minutes=build.INTERVAL_MINUTES)
        for series in self.readings.values():
            points = series["points"]
            self.assertEqual(len(points), 672)
            self.assertEqual(points[0]["t"], build.iso(start))
            self.assertEqual(points[-1]["t"], build.iso(epoch - step))
            parsed = [
                datetime.fromisoformat(
                    point["t"].replace("Z", "+00:00")
                )
                for point in points
            ]
            for previous, current in zip(parsed, parsed[1:]):
                self.assertEqual(current - previous, step)

    def test_seeded_anomalies_breach_thresholds_only_inside_windows(self) -> None:
        seeded = [
            alert for alert in self.alerts["value"]
            if alert["source"] == "seeded-anomaly"
        ]
        self.assertEqual(len(seeded), len(self.source["anomalies"]))
        by_key = {
            alert["alert_key"]: alert
            for alert in seeded
        }
        for row in self.source["anomalies"]:
            alert = by_key[row[0]]
            start_index, end_index = row[6], row[7]
            series = self.readings[alert["sensor_id"]]["points"]
            inside = [point["v"] for point in series[start_index:end_index + 1]]
            outside = [
                point["v"]
                for index, point in enumerate(series)
                if not start_index <= index <= end_index
            ]
            self.assertGreater(alert["peak_value"], alert["threshold"])
            self.assertEqual(alert["peak_value"], max(inside))
            self.assertLess(max(outside), alert["threshold"])
            self.assertEqual(series[start_index]["t"], alert["window_start"])
            self.assertEqual(series[end_index]["t"], alert["window_end"])

    def test_registry_hashes_counts_schemas_and_asset_joins(self) -> None:
        root_payload = (ROOT / "registry.json").read_bytes()
        self.assertEqual(
            root_payload,
            (ROOT / "site" / "registry.json").read_bytes(),
        )
        schema_name = "static-simulator-registry-1.0.schema.json"
        schema_payload = (ROOT / schema_name).read_bytes()
        self.assertEqual(
            hashlib.sha256(schema_payload).hexdigest(),
            "d8ef5272aa0339ae33d51335bcd2cb7c2a9be21559e83308d5a478807455d1fa",
        )
        self.assertEqual(
            schema_payload,
            (ROOT / "site" / schema_name).read_bytes(),
        )
        registry = json.loads(root_payload)
        schema = json.loads(schema_payload)
        root_keys = {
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
        }
        self.assertEqual(set(registry), root_keys)
        self.assertEqual(set(schema["required"]), root_keys)
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(
            registry["$schema"],
            (
                "https://kody-w.github.io/static-telemetry/"
                f"{schema_name}"
            ),
        )
        self.assertEqual(
            registry["schema"],
            "static-simulator-registry/1.0",
        )
        self.assertEqual(registry["profile"], "static-telemetry/1.0")
        self.assertEqual(registry["license"], {"spdx": "MIT", "path": "LICENSE"})
        self.assertEqual(
            set(registry["bases"]),
            {"repository", "pages", "raw", "api"},
        )
        self.assertEqual(
            registry["mediaTypes"],
            {
                "semanticJson": "application/json; charset=utf-8",
                "pagesJson": "application/json; charset=utf-8",
                "rawJson": "text/plain; charset=utf-8",
                "semanticSchema": (
                    "application/schema+json; charset=utf-8"
                ),
            },
        )
        self.assertRegex(registry["revision"], r"^sha256:[0-9a-f]{64}$")

        file_keys = {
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
        }
        paths = set()
        for entry in registry["files"]:
            self.assertEqual(set(entry), file_keys)
            self.assertNotIn(entry["path"], {"registry.json", "site/registry.json"})
            self.assertNotIn(entry["path"], paths)
            paths.add(entry["path"])
            source_path = ROOT / entry["sourcePath"]
            self.assertTrue(source_path.is_file(), entry["sourcePath"])
            payload = source_path.read_bytes()
            self.assertEqual(entry["bytes"], len(payload))
            self.assertEqual(
                entry["sha256"],
                hashlib.sha256(payload).hexdigest(),
            )
            self.assertEqual(
                entry["pagesMediaType"],
                "application/json; charset=utf-8",
            )
            self.assertEqual(
                entry["rawMediaType"],
                "text/plain; charset=utf-8",
            )
            self.assertEqual(
                entry["pagesUrl"],
                registry["bases"]["pages"] + entry["path"],
            )
            self.assertEqual(
                entry["rawUrl"],
                registry["bases"]["raw"] + entry["sourcePath"],
            )
            value = json.loads(payload)
            if entry["semanticMediaType"].startswith("application/schema+json"):
                self.assertEqual(entry["count"], 1)
            elif "readings/" in entry["path"]:
                self.assertEqual(entry["count"], len(value["points"]))
            else:
                self.assertEqual(entry["count"], value["count"])

        contract_keys = {"name", "version", "kind", "path", "sha256"}
        contract_paths = set()
        by_path = {entry["path"]: entry for entry in registry["files"]}
        for contract in registry["contracts"]:
            self.assertEqual(set(contract), contract_keys)
            self.assertEqual(contract["kind"], "json-schema")
            self.assertIn(contract["path"], by_path)
            self.assertEqual(
                contract["sha256"],
                by_path[contract["path"]]["sha256"],
            )
            contract_paths.add(contract["path"])
        schema_paths = {
            entry["path"]
            for entry in registry["files"]
            if entry["semanticMediaType"]
            == "application/schema+json; charset=utf-8"
        }
        self.assertEqual(contract_paths, schema_paths)
        self.assertEqual(
            contract_paths,
            {
                schema_name,
                "api/v1/schemas/write-command.json",
                "api/v1/schemas/write-receipt.json",
                "api/v1/schemas/write-rejection.json",
            },
        )

        join_keys = {
            "name",
            "sourceCollection",
            "sourceField",
            "targetRepository",
            "targetCollection",
            "targetField",
            "targetUrl",
            "cardinality",
            "description",
        }
        self.assertEqual(len(registry["joins"]), 2)
        for join in registry["joins"]:
            self.assertEqual(set(join), join_keys)
            self.assertEqual(join["sourceCollection"], "api/v1/sensors.json")
            self.assertEqual(
                join["targetRepository"],
                "kody-w/static-dynamics-365",
            )
        cadence = registry["extensions"]["cadence"]
        self.assertEqual(
            cadence,
            {"intervalMinutes": 15, "points": 672, "days": 7},
        )
        for name in ("license", "bases", "mediaTypes"):
            self.assertFalse(
                schema["properties"][name]["additionalProperties"]
            )
        for name in ("files", "contracts", "joins"):
            self.assertFalse(
                schema["properties"][name]["items"][
                    "additionalProperties"
                ]
            )
        self.assertTrue(
            schema["properties"]["extensions"]["additionalProperties"]
        )

    def test_all_published_api_json_is_tracked_and_cleaned_recursively(self) -> None:
        outputs = build.build_outputs(self.source)
        with tempfile.TemporaryDirectory(
            prefix=".test-static-telemetry-",
            dir=ROOT,
        ) as directory:
            destination = Path(directory)
            build.write_outputs(outputs, destination)
            stale = (
                destination
                / "site"
                / "api"
                / "legacy"
                / "nested"
                / "stale.json"
            )
            stale.parent.mkdir(parents=True)
            stale.write_text("{}\n", encoding="utf-8")
            stale_site_schema = (
                destination / "site" / "obsolete.schema.json"
            )
            stale_site_schema.write_text("{}\n", encoding="utf-8")
            stale_root_schema = (
                destination
                / "static-simulator-registry-0.9.schema.json"
            )
            stale_root_schema.write_text("{}\n", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    build.check_outputs(outputs, destination),
                    1,
                )
            build.write_outputs(outputs, destination)
            self.assertFalse(stale.exists())
            self.assertFalse(stale_site_schema.exists())
            self.assertFalse(stale_root_schema.exists())
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    build.check_outputs(outputs, destination),
                    0,
                )

    def test_anomalies_join_to_the_shared_world_stories(self) -> None:
        stories = {
            alert["account_name"]: alert["crm_case"]
            for alert in self.alerts["value"]
            if alert["source"] == "seeded-anomaly"
        }
        self.assertEqual(
            stories,
            {
                "Granite Peak Manufacturing": "CAS-260132",
                "Harbor Lights Grocery": "CAS-260138",
                "Prairie Wind Energy Cooperative": "CAS-260128",
            },
        )


class WriteBridgeTests(unittest.TestCase):
    """The write processor validates commands without touching repository state."""

    @staticmethod
    def create_command(**record):
        value = {
            "sensor_code": "TEL-0001",
            "alert_type": "manual_check",
        }
        value.update(record)
        return {
            "schema": "telemetry-write/1.0",
            "operation": "create",
            "entity": "alerts",
            "record": value,
        }

    def run_raw(self, command: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "scripts/process_write_issue.py",
                "--test",
                command,
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin"},
        )

    def run_command(self, command: dict) -> subprocess.CompletedProcess:
        return self.run_raw(json.dumps(command))

    def assert_error(self, result, code: str) -> dict:
        self.assertEqual(result.returncode, 1, result.stdout)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(
            payload["schema"],
            "telemetry-write-rejection/1.0",
        )
        self.assertEqual(payload["error"]["code"], code)
        return payload

    def test_rejects_wrong_schema(self) -> None:
        command = self.create_command()
        command["schema"] = "nope/1.0"
        payload = self.assert_error(
            self.run_command(command),
            "invalid_schema",
        )
        self.assertIn("telemetry-write/1.0", payload["error"]["message"])

    def test_rejects_unsupported_entity(self) -> None:
        command = self.create_command()
        command["entity"] = "sensors"
        payload = self.assert_error(
            self.run_command(command),
            "unsupported_operation",
        )
        self.assertEqual(
            payload["error"]["details"]["supported"],
            [
                {"entity": "alerts", "operation": "create"},
                {"entity": "alerts", "operation": "update"},
            ],
        )

    def test_rejects_unknown_sensor(self) -> None:
        result = self.run_command(
            self.create_command(sensor_code="TEL-9999")
        )
        self.assert_error(result, "sensor_not_found")

    def test_rejects_reopening_alerts(self) -> None:
        result = self.run_command(
            {
                "schema": "telemetry-write/1.0",
                "operation": "update",
                "entity": "alerts",
                "record": {
                    "alert_code": "ALT-260100",
                    "status": "active",
                },
            }
        )
        self.assert_error(result, "invalid_status")

    def test_requires_exact_command_and_record_keys(self) -> None:
        command = self.create_command()
        command["extra"] = True
        self.assert_error(
            self.run_command(command),
            "unexpected_keys",
        )
        for immutable_key in ("alert_id", "alert_code"):
            command = self.create_command()
            command["record"][immutable_key] = "not-mutable"
            self.assert_error(
                self.run_command(command),
                "unexpected_keys",
            )
        update = {
            "schema": "telemetry-write/1.0",
            "operation": "update",
            "entity": "alerts",
            "record": {
                "alert_code": "ALT-260100",
                "status": "closed",
                "alert_id": str(uuid.uuid4()),
            },
        }
        self.assert_error(self.run_command(update), "unexpected_keys")

    def test_rejects_multiple_fences_and_duplicate_json_keys(self) -> None:
        command = json.dumps(self.create_command())
        with self.assertRaises(processor.WriteError) as multiple:
            processor.extract_command(
                f"```json\n{command}\n```\n```text\nextra\n```"
            )
        self.assertEqual(multiple.exception.code, "command_fence_count")
        for malformed in (
            f"prefix ```json\n{command}\n```",
            f"  ```json\n{command}\n```",
            f"```json \n{command}\n```",
            f"```json\n{command}\n``` ",
        ):
            with self.assertRaises(processor.WriteError) as not_line_exact:
                processor.extract_command(malformed)
            self.assertEqual(
                not_line_exact.exception.code,
                "command_fence_count",
            )

        duplicate = (
            '{"schema":"telemetry-write/1.0","schema":"other",'
            '"operation":"create","entity":"alerts","record":{}}'
        )
        with self.assertRaises(processor.WriteError) as duplicate_error:
            processor.parse_json(duplicate)
        self.assertEqual(
            duplicate_error.exception.code,
            "duplicate_json_key",
        )

    def test_rejects_non_standard_and_non_finite_numbers(self) -> None:
        for constant in ("NaN", "Infinity", "-Infinity"):
            result = self.run_raw(
                '{"schema":"telemetry-write/1.0",'
                '"operation":"create","entity":"alerts","record":{'
                '"sensor_code":"TEL-0001","alert_type":"manual_check",'
                f'"threshold":{constant}'
                "}}"
            )
            self.assert_error(result, "invalid_json_constant")

        source = copy.deepcopy(build.load_source())
        command = self.create_command(threshold=math.nan)
        with self.assertRaises(processor.WriteError) as non_finite:
            processor.apply_command(source, command)
        self.assertEqual(non_finite.exception.code, "invalid_threshold")

    def test_rejects_out_of_bounds_and_boolean_thresholds(self) -> None:
        for threshold, code in (
            (1_000_000.01, "threshold_out_of_bounds"),
            (-1_000_000.01, "threshold_out_of_bounds"),
            (10 ** 1000, "threshold_out_of_bounds"),
            (True, "invalid_threshold"),
        ):
            self.assert_error(
                self.run_command(
                    self.create_command(threshold=threshold)
                ),
                code,
            )

    def test_rejects_untrimmed_notes_and_surrogate_keys_structurally(self) -> None:
        self.assert_error(
            self.run_command(
                self.create_command(note=" Synthetic note.")
            ),
            "invalid_note",
        )
        command = self.create_command()
        command["record"]["\ud800"] = "surrogate-key"
        payload = self.assert_error(
            self.run_command(command),
            "unexpected_keys",
        )
        self.assertIn("\\ud800", json.dumps(payload, ensure_ascii=True))
        command_schema = read_json(
            API / "schemas" / "write-command.json"
        )
        note_pattern = command_schema["oneOf"][0]["properties"]["record"][
            "properties"
        ]["note"]["pattern"]
        self.assertIsNotNone(re.fullmatch(note_pattern, "Synthetic note."))
        self.assertIsNone(re.fullmatch(note_pattern, " Synthetic note."))
        self.assertIsNone(re.fullmatch(note_pattern, "Synthetic note. "))

    def test_requires_exactly_one_sensor_selector(self) -> None:
        neither = self.create_command()
        del neither["record"]["sensor_code"]
        self.assert_error(
            self.run_command(neither),
            "invalid_sensor_selector",
        )
        both = self.create_command(
            sensor_id=str(
                uuid.uuid5(
                    uuid.UUID(build.load_source()["namespace"]),
                    "static-telemetry/sensors/0",
                )
            )
        )
        self.assert_error(
            self.run_command(both),
            "invalid_sensor_selector",
        )

    def test_manual_numbering_never_depends_on_anomaly_count(self) -> None:
        baseline = copy.deepcopy(build.load_source())
        inserted = copy.deepcopy(baseline)
        inserted["anomalies"].insert(
            0,
            [
                "ALT-260999",
                "TEL-0001",
                "numbering_probe",
                "info",
                100.0,
                1.0,
                1,
                2,
                "active",
                "Synthetic numbering probe",
            ],
        )
        baseline_result = processor.apply_command(
            baseline, self.create_command()
        )[2]
        inserted_result = processor.apply_command(
            inserted, self.create_command()
        )[2]
        self.assertEqual(
            baseline_result["alert_key"],
            inserted_result["alert_key"],
        )
        self.assertGreaterEqual(
            build.alert_sequence(baseline_result["alert_key"]),
            processor.MANUAL_ALERT_CODE_START,
        )
        self.assertEqual(
            baseline_result["alert_id"],
            inserted_result["alert_id"],
        )

    def test_processor_targets_stable_keys_after_source_reorder(self) -> None:
        source = copy.deepcopy(build.load_source())
        source["sensors"].reverse()
        source["anomalies"].reverse()
        target = next(
            row for row in source["anomalies"]
            if row[0] == "ALT-260100"
        )
        target[8] = "active"
        processor.apply_command(
            source,
            {
                "schema": "telemetry-write/1.0",
                "operation": "update",
                "entity": "alerts",
                "record": {
                    "alert_code": "ALT-260100",
                    "status": "acknowledged",
                },
            },
        )
        self.assertEqual(target[8], "acknowledged")
        created = processor.apply_command(
            source,
            self.create_command(sensor_code="TEL-0001"),
        )[2]
        self.assertEqual(created["sensor_key"], "TEL-0001")
        self.assertEqual(source["manual_alerts"][-1][1], "TEL-0001")

    def test_enforces_forward_only_status_transitions(self) -> None:
        source = copy.deepcopy(build.load_source())
        source["anomalies"][0][8] = "active"

        def update(status):
            return {
                "schema": "telemetry-write/1.0",
                "operation": "update",
                "entity": "alerts",
                "record": {
                    "alert_code": "ALT-260100",
                    "status": status,
                },
            }

        processor.apply_command(source, update("acknowledged"))
        self.assertEqual(source["anomalies"][0][8], "acknowledged")
        processor.apply_command(source, update("closed"))
        self.assertEqual(source["anomalies"][0][8], "closed")
        for status in ("acknowledged", "closed"):
            with self.assertRaises(processor.WriteError) as terminal:
                processor.apply_command(source, update(status))
            self.assertEqual(
                terminal.exception.code,
                "invalid_status_transition",
            )
        with self.assertRaises(processor.WriteError) as reopening:
            processor.apply_command(source, update("active"))
        self.assertEqual(reopening.exception.code, "invalid_status")

        direct_close = copy.deepcopy(build.load_source())
        direct_close["anomalies"][0][8] = "active"
        processor.apply_command(direct_close, update("closed"))
        self.assertEqual(direct_close["anomalies"][0][8], "closed")

    def test_receipt_ledger_makes_replays_idempotent(self) -> None:
        source = build.load_source()
        with tempfile.TemporaryDirectory(
            prefix=".test-static-telemetry-",
            dir=ROOT,
        ) as directory:
            source_path = Path(directory) / "source.json"
            source_path.write_text(
                json.dumps(source, indent=2) + "\n",
                encoding="utf-8",
            )
            command = self.create_command(
                threshold=72.5,
                note="Synthetic operator observation.",
            )
            issue_number = (
                max(
                    (
                        entry["issue_number"]
                        for entry in source["write_receipts"]
                    ),
                    default=0,
                )
                + 1
            )
            identity = issue_identity(issue_number)
            with mock.patch.dict(
                os.environ,
                {"GITHUB_REPOSITORY": "kody-w/static-telemetry"},
            ):
                first = processor.process(
                    command,
                    identity,
                    source_path,
                )
                replay = processor.process(
                    command,
                    identity,
                    source_path,
                )
            self.assertTrue(first["changed"])
            self.assertFalse(first["replayed"])
            self.assertFalse(replay["changed"])
            self.assertTrue(replay["replayed"])
            self.assertEqual(first["receipt_id"], replay["receipt_id"])
            self.assertIn(
                f"?receipt={first['receipt_id']}",
                first["read_url"],
            )
            persisted = processor.load_json(source_path)
            self.assertEqual(
                len(persisted["manual_alerts"]),
                len(source["manual_alerts"]) + 1,
            )
            self.assertEqual(
                len(persisted["write_receipts"]),
                len(source["write_receipts"]) + 1,
            )
            existing_manual_numbers = [
                build.alert_sequence(row[0])
                for row in source["manual_alerts"]
            ]
            expected_key = "ALT-{:06d}".format(
                max(
                    existing_manual_numbers,
                    default=processor.MANUAL_ALERT_CODE_START - 1,
                )
                + 1
            )
            self.assertEqual(
                first["result"]["alert_code"],
                expected_key,
            )
            self.assertEqual(first["result"]["alert_key"], expected_key)
            expected_id = build.alert_id_from_key(
                uuid.UUID(source["namespace"]),
                expected_key,
            )
            self.assertEqual(first["result"]["alert_id"], expected_id)
            ledger_entry = persisted["write_receipts"][-1]
            self.assertEqual(
                {
                    key: ledger_entry[key]
                    for key in processor.ISSUE_IDENTITY_KEYS
                },
                identity,
            )
            generated = json.loads(
                build.build_outputs(persisted)[
                    "site/api/v1/alerts.json"
                ]
            )
            created = next(
                alert
                for alert in generated["value"]
                if alert["alert_code"] == first["result"]["alert_code"]
            )
            self.assertEqual(created["alert_id"], expected_id)
            self.assertEqual(created["note"], command["record"]["note"])

            conflict = copy.deepcopy(command)
            conflict["record"]["note"] = "A different synthetic note."
            with self.assertRaises(processor.WriteError) as rejected:
                processor.process(
                    conflict,
                    identity,
                    source_path,
                )
            self.assertEqual(
                rejected.exception.code,
                "issue_command_conflict",
            )

            tampered = copy.deepcopy(persisted)
            tampered["manual_alerts"][
                len(source["manual_alerts"])
            ][0] = "ALT-900099"
            with self.assertRaises(build.BuildError):
                build.validate_source(tampered)
            tampered = copy.deepcopy(persisted)
            tampered["write_receipts"][
                len(source["write_receipts"])
            ]["receipt"]["result"][
                "alert_code"
            ] = "ALT-999999"
            with self.assertRaises(build.BuildError):
                build.validate_source(tampered)
            tampered = copy.deepcopy(persisted)
            tampered["write_receipts"][-1][
                "repository_node_id"
            ] = "R_tampered"
            with self.assertRaises(build.BuildError):
                build.validate_source(tampered)

            status_tampered = copy.deepcopy(persisted)
            status_tampered["manual_alerts"][-1][6] = "acknowledged"
            with self.assertRaisesRegex(
                build.BuildError,
                "final receipt status",
            ):
                build.validate_source(status_tampered)
            source_path.write_text(
                json.dumps(status_tampered, indent=2) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(processor.WriteError) as divergence:
                processor.process(command, identity, source_path)
            self.assertEqual(divergence.exception.code, "invalid_source")

    def test_atomic_save_refuses_non_json_numbers(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix=".test-static-telemetry-",
            dir=ROOT,
        ) as directory:
            path = Path(directory) / "source.json"
            path.write_text('{"safe": true}\n', encoding="utf-8")
            original = path.read_bytes()
            with self.assertRaises(processor.WriteError) as rejected:
                processor.atomic_save_json(path, {"unsafe": math.inf})
            self.assertEqual(rejected.exception.code, "invalid_source")
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(
                list(path.parent.glob(".source.json.*.tmp")),
                [],
            )

    def test_parent_directory_fsync_only_suppresses_unsupported_errno(self) -> None:
        with tempfile.TemporaryDirectory(
            prefix=".test-static-telemetry-",
            dir=ROOT,
        ) as directory:
            path = Path(directory) / "source.json"

            def fsync_with(error_number):
                calls = 0

                def fake_fsync(_descriptor):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise OSError(error_number, "directory fsync")

                return fake_fsync

            with mock.patch.object(
                processor.os,
                "fsync",
                side_effect=fsync_with(errno.EINVAL),
            ):
                processor.atomic_save_json(path, {"ok": True})
            self.assertEqual(read_json(path), {"ok": True})

            with mock.patch.object(
                processor.os,
                "fsync",
                side_effect=fsync_with(errno.EIO),
            ):
                with self.assertRaises(OSError) as failure:
                    processor.atomic_save_json(path, {"ok": False})
            self.assertEqual(failure.exception.errno, errno.EIO)

    def test_update_receipts_replay_and_preserve_terminal_state(self) -> None:
        source = build.load_source()
        source["write_receipts"] = [
            entry
            for entry in source["write_receipts"]
            if not (
                entry["command"]["operation"] == "update"
                and entry["command"]["record"]["alert_code"]
                == "ALT-260100"
            )
        ]
        source["anomalies"][0][8] = "active"
        issue_number = (
            max(
                (
                    entry["issue_number"]
                    for entry in source["write_receipts"]
                ),
                default=0,
            )
            + 10
        )

        def command(status):
            return {
                "schema": "telemetry-write/1.0",
                "operation": "update",
                "entity": "alerts",
                "record": {
                    "alert_code": "ALT-260100",
                    "status": status,
                },
            }

        with tempfile.TemporaryDirectory(
            prefix=".test-static-telemetry-",
            dir=ROOT,
        ) as directory:
            source_path = Path(directory) / "source.json"
            source_path.write_text(
                json.dumps(source, indent=2) + "\n",
                encoding="utf-8",
            )
            acknowledged = processor.process(
                command("acknowledged"),
                issue_identity(issue_number),
                source_path,
            )
            replay = processor.process(
                command("acknowledged"),
                issue_identity(issue_number),
                source_path,
            )
            self.assertTrue(acknowledged["changed"])
            self.assertFalse(replay["changed"])
            closed = processor.process(
                command("closed"),
                issue_identity(issue_number + 1),
                source_path,
            )
            self.assertEqual(closed["result"]["previous_status"], "acknowledged")
            persisted = processor.load_json(source_path)
            self.assertEqual(persisted["anomalies"][0][8], "closed")
            build.validate_source(persisted)
            with self.assertRaises(processor.WriteError) as terminal:
                processor.process(
                    command("closed"),
                    issue_identity(issue_number + 2),
                    source_path,
                )
            self.assertEqual(
                terminal.exception.code,
                "invalid_status_transition",
            )

    def test_event_requires_exact_approval_label_open_state_and_prefix(self) -> None:
        command = self.create_command()
        event = {
            "action": "labeled",
            "label": {"name": "write-approved"},
            "repository": {
                "id": processor.REPOSITORY_ID,
                "node_id": processor.REPOSITORY_NODE_ID,
                "full_name": processor.REPOSITORY_NAME,
            },
            "issue": {
                "node_id": "I_TEST_12",
                "number": 12,
                "state": "open",
                "title": "[TEL] synthetic observation",
                "body": f"```json\n{json.dumps(command)}\n```",
            },
        }
        identity, parsed = processor.command_from_event(event)
        self.assertEqual(identity, issue_identity(12))
        self.assertEqual(parsed, command)
        cases = [
            ("action", "edited", "invalid_event"),
            ("label", {"name": "Write-Approved"}, "approval_required"),
        ]
        for key, value, code in cases:
            invalid = copy.deepcopy(event)
            invalid[key] = value
            with self.assertRaises(processor.WriteError) as rejected:
                processor.command_from_event(invalid)
            self.assertEqual(rejected.exception.code, code)
        closed = copy.deepcopy(event)
        closed["issue"]["state"] = "closed"
        with self.assertRaises(processor.WriteError) as rejected:
            processor.command_from_event(closed)
        self.assertEqual(rejected.exception.code, "invalid_issue")
        bad_title = copy.deepcopy(event)
        bad_title["issue"]["title"] = "[TEL]not actually prefixed"
        with self.assertRaises(processor.WriteError) as rejected:
            processor.command_from_event(bad_title)
        self.assertEqual(rejected.exception.code, "invalid_title")
        wrong_repository = copy.deepcopy(event)
        wrong_repository["repository"]["id"] += 1
        with self.assertRaises(processor.WriteError) as rejected:
            processor.command_from_event(wrong_repository)
        self.assertEqual(
            rejected.exception.code,
            "repository_identity_mismatch",
        )


class WorkflowContractTests(unittest.TestCase):
    def test_public_landing_contract_and_accessibility_hooks(self) -> None:
        self.assertTrue((ROOT / "site" / ".nojekyll").is_file())
        landing = (ROOT / "site" / "index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("a:focus-visible", landing)
        self.assertIn("text-decoration: underline", landing)
        self.assertIn(
            "github.com/kody-w/static-telemetry/blob/main/API.md",
            landing,
        )
        self.assertIn("registry.json", landing)
        self.assertIn("Submit synthetic data only", landing)
        self.assertIn("<noscript>", landing)
        self.assertIn("JavaScript-free access", landing)
        self.assertIn("replaceChildren", landing)
        self.assertIn("direct links remain available", landing)

    def test_actions_are_pinned_to_full_commit_shas(self) -> None:
        workflows = ROOT / ".github" / "workflows"
        uses_lines = []
        for path in workflows.glob("*.yml"):
            uses_lines.extend(
                line.strip()
                for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip().startswith("uses:")
            )
        self.assertGreaterEqual(len(uses_lines), 9)
        for line in uses_lines:
            self.assertRegex(
                line,
                r"^uses: [A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}"
                r"(?:\s+# .+)?$",
            )

    def test_write_workflow_requires_exact_approved_label_and_actor_access(self) -> None:
        workflow = (
            ROOT / ".github" / "workflows" / "write-api.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("types: [labeled]", workflow)
        self.assertIn(
            "github.event.label.name == 'write-approved'",
            workflow,
        )
        self.assertIn(
            "github.event.issue.state == 'open'",
            workflow,
        )
        self.assertIn("/collaborators/${LABEL_ACTOR}/permission", workflow)
        self.assertRegex(
            workflow,
            r"admin:\*\|write:\*\|\*:maintain",
        )
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("queue: max", workflow)
        self.assertIn("GH_REPO: ${{ github.repository }}", workflow)
        self.assertIn(
            '"?? .write-result.json"',
            workflow,
        )
        self.assertIn('--field "expected_sha=${PUSHED_SHA}"', workflow)
        self.assertIn("git ls-remote --exit-code", workflow)
        self.assertIn('gh run watch "$run_id"', workflow)
        self.assertNotIn(
            "${{ github.event.issue.title }}",
            workflow,
        )

    def test_pages_workflow_does_not_cancel_in_progress_deployments(self) -> None:
        workflow = (
            ROOT / ".github" / "workflows" / "pages.yml"
        ).read_text(encoding="utf-8")
        self.assertIn("permissions: {}", workflow)
        self.assertIn("pages: write", workflow)
        self.assertIn("id-token: write", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("queue: max", workflow)
        self.assertIn("expected_sha:", workflow)
        self.assertIn("git rev-parse origin/main", workflow)
        self.assertIn('test "$(git rev-parse HEAD)" = "$EXPECTED_SHA"', workflow)


if __name__ == "__main__":
    unittest.main()
