#!/usr/bin/env python3
"""Write API bridge — GitHub Issues in, deterministic telemetry out.

The read API is static JSON on GitHub Pages. Writes arrive as GitHub
Issues titled "[TEL] ..." carrying a fenced ```json command in the SAME
field shapes the read API serves. This processor validates the command,
mutates ``data/source.json`` (the authored truth), and the workflow then
reruns ``build.py`` (deterministic expansion), runs the test suite,
commits, and Pages redeploys — so a write becomes globally readable in
about a minute. Near-real-time CRUD with no server.

Command shape (issue body, inside a ```json fence):

    {
      "schema": "telemetry-write/1.0",
      "operation": "create",              // create | update
      "entity": "alerts",
      "record": {
        "sensor_code": "TEL-0020",        // or "sensor_id": "<uuid>"
        "alert_type": "temperature_excursion",
        "severity": "warning",            // info | warning | critical
        "threshold": 8.0,
        "note": "Door left open during restock; case temp drifting."
      }
    }

Addressing for update: alerts by ``alert_code`` (ALT-xxxxxx).

Simulator policy (v1):
  * create: alerts only (a manual operator observation on an existing
    sensor). Sensors and their series are authored truth — the sensor
    fleet only changes by pull request.
  * update: alert ``status`` only — acknowledge or close. Seeded
    anomaly alerts and manual alerts are both addressable.
  * Everything else is rejected with a clear error.

Usage:
  python3 scripts/process_write_issue.py --event-path "$GITHUB_EVENT_PATH"
  python3 scripts/process_write_issue.py --test '{"schema": ...}'
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE_PATH = ROOT / "data" / "source.json"

WRITE_SCHEMA = "telemetry-write/1.0"
TITLE_PREFIX = "[TEL]"
SEVERITIES = {"info", "warning", "critical"}
UPDATE_STATUSES = {"acknowledged", "closed"}
TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{2,39}$")
NOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,;:'\"!?%/()\-]{1,399}$")


class WriteError(ValueError):
    pass


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def extract_command(body: str) -> dict:
    match = re.search(r"```json\s*\n(.*?)```", body or "", re.DOTALL)
    if not match:
        raise WriteError("No ```json fenced command found in the issue body")
    try:
        command = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise WriteError(f"Command is not valid JSON: {exc}") from exc
    if not isinstance(command, dict) or command.get("schema") != WRITE_SCHEMA:
        raise WriteError(f"Command schema must be '{WRITE_SCHEMA}'")
    return command


def record_guid(source: dict, entity: str, index: int) -> str:
    namespace = uuid.UUID(source["namespace"])
    return str(uuid.uuid5(namespace, f"static-telemetry/{entity}/{index}"))


def sensor_index(source: dict, record: dict) -> int:
    code = record.get("sensor_code")
    if isinstance(code, str):
        match = re.fullmatch(r"TEL-(\d{4})", code.strip())
        if not match:
            raise WriteError("sensor_code must look like TEL-0001")
        index = int(match.group(1)) - 1
        if not 0 <= index < len(source["sensors"]):
            raise WriteError(f"No sensor with code {code}")
        return index
    sensor_id = record.get("sensor_id")
    if isinstance(sensor_id, str):
        for index in range(len(source["sensors"])):
            if record_guid(source, "sensors", index) == sensor_id.strip().lower():
                return index
        raise WriteError(f"No sensor with id {sensor_id}")
    raise WriteError("Provide sensor_code (TEL-xxxx) or sensor_id (uuid)")


def create_alert(source: dict, record: dict) -> dict:
    index = sensor_index(source, record)
    alert_type = record.get("alert_type")
    if not isinstance(alert_type, str) or not TYPE_RE.fullmatch(alert_type):
        raise WriteError(
            "alert_type must be 3-40 chars of lowercase snake_case "
            "(e.g. temperature_excursion)"
        )
    severity = record.get("severity", "warning")
    if severity not in SEVERITIES:
        raise WriteError(f"severity must be one of {sorted(SEVERITIES)}")
    threshold = record.get("threshold", 0)
    if not isinstance(threshold, (int, float)) or isinstance(threshold, bool):
        raise WriteError("threshold must be a number")
    note = record.get("note", "Manual operator observation.")
    if not isinstance(note, str) or not NOTE_RE.fullmatch(note.strip()):
        raise WriteError("note must be 2-400 chars of plain text")
    alert_index = len(source["anomalies"]) + len(source["manual_alerts"])
    source["manual_alerts"].append(
        [index, alert_type, severity, float(threshold), note.strip(), "active"]
    )
    return {
        "entity": "alerts",
        "operation": "create",
        "alert_code": f"ALT-{260100 + alert_index:06d}",
        "alert_id": record_guid(source, "alerts", alert_index),
        "sensor_code": f"TEL-{1 + index:04d}",
        "status": "active",
    }


def update_alert(source: dict, record: dict) -> dict:
    code = record.get("alert_code")
    match = re.fullmatch(r"ALT-(\d{6})", str(code or "").strip())
    if not match:
        raise WriteError("update addresses alerts by alert_code (ALT-xxxxxx)")
    index = int(match.group(1)) - 260100
    total = len(source["anomalies"]) + len(source["manual_alerts"])
    if not 0 <= index < total:
        raise WriteError(f"No alert with alert_code {code}")
    status = record.get("status")
    if status not in UPDATE_STATUSES:
        raise WriteError(
            "status must be 'acknowledged' or 'closed' — reopening is not "
            "in the v1 write surface"
        )
    if index < len(source["anomalies"]):
        source["anomalies"][index][7] = status
    else:
        source["manual_alerts"][index - len(source["anomalies"])][5] = status
    return {
        "entity": "alerts",
        "operation": "update",
        "alert_code": code,
        "changed": ["status"],
        "status": status,
    }


HANDLERS = {
    ("create", "alerts"): create_alert,
    ("update", "alerts"): update_alert,
}


def process(command: dict) -> dict:
    if not isinstance(command, dict) or command.get("schema") != WRITE_SCHEMA:
        raise WriteError(f"Command schema must be '{WRITE_SCHEMA}'")
    operation = command.get("operation")
    entity = command.get("entity")
    record = command.get("record")
    if not isinstance(record, dict):
        raise WriteError("'record' must be an object")
    handler = HANDLERS.get((operation, entity))
    if handler is None:
        supported = ", ".join(f"{op} {ent}" for op, ent in sorted(HANDLERS))
        raise WriteError(
            f"Unsupported operation '{operation} {entity}'. Supported: {supported}"
        )
    source = load_json(SOURCE_PATH)
    receipt = handler(source, record)
    save_json(SOURCE_PATH, source)
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" in repository:
        owner, name = repository.split("/", 1)
        receipt["read_url"] = f"https://{owner}.github.io/{name}/api/v1/alerts.json"
    else:
        receipt["read_url"] = "api/v1/alerts.json"
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event-path")
    parser.add_argument("--test")
    args = parser.parse_args()

    try:
        if args.test:
            command = json.loads(args.test)
        else:
            event = load_json(Path(args.event_path or os.environ["GITHUB_EVENT_PATH"]))
            issue = event.get("issue", {})
            title = issue.get("title", "")
            if not title.startswith(TITLE_PREFIX):
                print(json.dumps({"skipped": f"title lacks {TITLE_PREFIX} prefix"}))
                return 0
            command = extract_command(issue.get("body", ""))
        receipt = process(command)
    except (WriteError, KeyError, json.JSONDecodeError) as exc:
        error = {"ok": False, "error": str(exc)}
        print(json.dumps(error, indent=2))
        output = os.environ.get("GITHUB_OUTPUT")
        if output:
            with open(output, "a", encoding="utf-8") as fh:
                fh.write("ok=false\n")
                fh.write(f"receipt={json.dumps(error)}\n")
        return 1

    receipt["ok"] = True
    print(json.dumps(receipt, indent=2))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write("ok=true\n")
            fh.write(f"receipt={json.dumps(receipt)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
