"""Contract tests for the deterministic telemetry build (stdlib unittest)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("telemetry_build", ROOT / "build.py")
assert SPEC and SPEC.loader
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)

API = ROOT / "site" / "api" / "v1"


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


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
        for index, sensor in enumerate(self.sensors["value"]):
            expected = str(uuid.uuid5(self.namespace, f"static-telemetry/sensors/{index}"))
            self.assertEqual(sensor["sensor_id"], expected)
            self.assertEqual(sensor["sensor_code"], f"TEL-{1 + index:04d}")
        for index, alert in enumerate(self.alerts["value"]):
            expected = str(uuid.uuid5(self.namespace, f"static-telemetry/alerts/{index}"))
            self.assertEqual(alert["alert_id"], expected)
            self.assertEqual(alert["alert_code"], f"ALT-{260100 + index:06d}")

    def test_pinned_identifier_vector(self) -> None:
        # Pins the UUIDv5 recipe itself — if the namespace or name format
        # drifts, this catches it even though both sides use uuid5.
        self.assertEqual(
            self.sensors["value"][0]["sensor_id"],
            "bf005fba-4623-5bf4-8217-d5a0419f439c",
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

    def test_all_18_live_crm_assets_have_a_sensor(self) -> None:
        covered = {
            sensor["asset_id"]
            for sensor in self.sensors["value"]
            if sensor["asset_id"] is not None
        }
        self.assertEqual(covered, {row[0] for row in self.source["assets"]})
        self.assertEqual(len(self.source["assets"]), 18)

    def test_timestamps_derive_from_the_fixed_epoch(self) -> None:
        epoch = datetime.fromisoformat(self.source["epoch"].replace("Z", "+00:00"))
        start = epoch - timedelta(minutes=build.INTERVAL_MINUTES * build.POINTS)
        step = timedelta(minutes=build.INTERVAL_MINUTES)
        for series in self.readings.values():
            points = series["points"]
            self.assertEqual(points[0]["t"], build.iso(start))
            self.assertEqual(points[-1]["t"], build.iso(epoch - step))
            for offset in (1, len(points) // 2, len(points) - 1):
                expected = build.iso(start + step * offset)
                self.assertEqual(points[offset]["t"], expected)

    def test_seeded_anomalies_breach_thresholds_only_inside_windows(self) -> None:
        seeded = [
            alert for alert in self.alerts["value"]
            if alert["source"] == "seeded-anomaly"
        ]
        self.assertEqual(len(seeded), len(self.source["anomalies"]))
        for alert, row in zip(seeded, self.source["anomalies"]):
            start_index, end_index = row[5], row[6]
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
    """The write processor validates commands without touching real state."""

    def run_command(self, command: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                "scripts/process_write_issue.py",
                "--test",
                json.dumps(command),
            ],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin"},
        )

    def test_rejects_wrong_schema(self) -> None:
        result = self.run_command({"schema": "nope/1.0", "operation": "create",
                                   "entity": "alerts", "record": {}})
        self.assertEqual(result.returncode, 1)
        self.assertIn("Command schema must be 'telemetry-write/1.0'", result.stdout)

    def test_rejects_unsupported_entity(self) -> None:
        result = self.run_command({
            "schema": "telemetry-write/1.0",
            "operation": "create",
            "entity": "sensors",
            "record": {"sensor_code": "TEL-0001"},
        })
        self.assertEqual(result.returncode, 1)
        self.assertIn("Supported: create alerts, update alerts", result.stdout)

    def test_rejects_unknown_sensor(self) -> None:
        result = self.run_command({
            "schema": "telemetry-write/1.0",
            "operation": "create",
            "entity": "alerts",
            "record": {"sensor_code": "TEL-9999", "alert_type": "manual_check"},
        })
        self.assertEqual(result.returncode, 1)
        self.assertIn("No sensor with code", result.stdout)

    def test_rejects_reopening_alerts(self) -> None:
        result = self.run_command({
            "schema": "telemetry-write/1.0",
            "operation": "update",
            "entity": "alerts",
            "record": {"alert_code": "ALT-260100", "status": "active"},
        })
        self.assertEqual(result.returncode, 1)
        self.assertIn("acknowledged", result.stdout)


if __name__ == "__main__":
    unittest.main()
