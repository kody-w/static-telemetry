#!/usr/bin/env python3
"""Validate an approved GitHub Issue command and update authored telemetry."""

from __future__ import annotations

import argparse
import copy
import errno
import json
import math
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import build as telemetry_build  # noqa: E402
from telemetry_contract import (  # noqa: E402
    APPROVAL_LABEL,
    COMMAND_KEYS,
    CREATE_ALERT_OPTIONAL_KEYS,
    CREATE_ALERT_REQUIRED_KEYS,
    DISTRIBUTION_BASE,
    MANUAL_ALERT_CODE_START,
    RECEIPT_SCHEMA,
    REJECTION_SCHEMA,
    REPOSITORY_ID,
    REPOSITORY_NAME,
    REPOSITORY_NODE_ID,
    SEVERITIES,
    STATUS_TRANSITIONS,
    SUPPORTED_OPERATIONS,
    THRESHOLD_MAX,
    THRESHOLD_MIN,
    TITLE_PREFIX,
    UPDATE_ALERT_OPTIONAL_KEYS,
    UPDATE_ALERT_REQUIRED_KEYS,
    UPDATE_STATUSES,
    WRITE_SCHEMA,
    command_sha256,
    receipt_id,
)

SOURCE_PATH = ROOT / "data" / "source.json"

TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{2,39}$")
NOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,;:'\"!?%/()\-]{1,399}$")
SENSOR_CODE_RE = re.compile(r"^TEL-([0-9]{4})$")
ALERT_CODE_RE = re.compile(r"^ALT-([0-9]{6})$")
NODE_ID_RE = re.compile(r"^[A-Za-z0-9_+=/\-]{1,100}$")
REPOSITORY_RE = re.compile(
    r"^(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<name>[A-Za-z0-9_.-]{1,100})$"
)
ISSUE_IDENTITY_KEYS = frozenset(
    {
        "repository_id",
        "repository_node_id",
        "issue_node_id",
        "issue_number",
    }
)


class WriteError(ValueError):
    """A public, machine-readable command rejection."""

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details

    def payload(
        self,
        issue_identity: dict[str, Any] | None = None,
        command_hash: str | None = None,
    ) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = self.details
        payload: dict[str, Any] = {
            "schema": REJECTION_SCHEMA,
            "ok": False,
            "error": error,
        }
        if issue_identity is not None:
            for key in ISSUE_IDENTITY_KEYS:
                if key in issue_identity:
                    payload[key] = issue_identity[key]
        if command_hash is not None:
            payload["command_sha256"] = command_hash
        return payload


def _reject_constant(value: str) -> None:
    raise WriteError(
        "invalid_json_constant",
        f"JSON constant {value!r} is not allowed",
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise WriteError(
                "duplicate_json_key",
                f"Duplicate JSON key {key!r} is not allowed",
                {"key": key},
            )
        value[key] = item
    return value


def parse_json(text: str, context: str = "JSON") -> Any:
    """Parse strict RFC 8259 JSON, rejecting duplicate keys and constants."""
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except WriteError:
        raise
    except json.JSONDecodeError as exc:
        raise WriteError(
            "invalid_json",
            f"{context} is not valid JSON: {exc.msg}",
            {"line": exc.lineno, "column": exc.colno},
        ) from exc


def load_json(path: Path) -> dict[str, Any]:
    value = parse_json(path.read_text(encoding="utf-8"), path.name)
    if not isinstance(value, dict):
        raise WriteError("invalid_source", f"{path.name} must contain an object")
    return value


def atomic_save_json(path: Path, data: dict[str, Any]) -> None:
    """Strictly serialize and atomically replace a JSON file beside itself."""
    try:
        payload = json.dumps(
            data,
            allow_nan=False,
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    except (TypeError, ValueError) as exc:
        raise WriteError(
            "invalid_source",
            "Refusing to save source data that is not strict JSON",
        ) from exc

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            try:
                os.fsync(directory_fd)
            except OSError as exc:
                unsupported = {
                    errno.EINVAL,
                    getattr(errno, "ENOTSUP", errno.EINVAL),
                    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
                }
                if exc.errno not in unsupported:
                    raise
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def _display_keys(keys: set[Any] | frozenset[Any]) -> list[str]:
    return sorted((str(key) for key in keys))


def require_exact_keys(
    value: dict[str, Any],
    required: frozenset[str],
    optional: frozenset[str],
    path: str,
) -> None:
    keys = set(value)
    missing = set(required) - keys
    unexpected = keys - set(required) - set(optional)
    if missing:
        raise WriteError(
            "missing_keys",
            f"{path} is missing required keys: {', '.join(_display_keys(missing))}",
            {"path": path, "missing": _display_keys(missing)},
        )
    if unexpected:
        raise WriteError(
            "unexpected_keys",
            f"{path} contains unsupported keys: "
            f"{', '.join(_display_keys(unexpected))}",
            {"path": path, "unexpected": _display_keys(unexpected)},
        )


def extract_command(body: str) -> dict[str, Any]:
    if not isinstance(body, str):
        raise WriteError("invalid_issue", "Issue body must be text")
    lines = body.splitlines()
    markers = [
        (index, line)
        for index, line in enumerate(lines)
        if line.strip().startswith("```")
    ]
    if (
        len(markers) != 2
        or markers[0][1] != "```json"
        or markers[1][1] != "```"
        or markers[1][0] <= markers[0][0]
    ):
        raise WriteError(
            "command_fence_count",
            "Issue body must contain exactly one line equal to ```json and "
            "one later line equal to ```, with no other fence lines",
            {"fence_lines": len(markers)},
        )
    command_text = "\n".join(
        lines[markers[0][0] + 1:markers[1][0]]
    )
    command = parse_json(command_text, "Command")
    if not isinstance(command, dict):
        raise WriteError("invalid_command", "Command must be a JSON object")
    return command


def validate_command(command: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    if not isinstance(command, dict):
        raise WriteError("invalid_command", "Command must be a JSON object")
    require_exact_keys(command, COMMAND_KEYS, frozenset(), "command")
    if command["schema"] != WRITE_SCHEMA:
        raise WriteError(
            "invalid_schema",
            f"Command schema must be {WRITE_SCHEMA!r}",
            {"expected": WRITE_SCHEMA},
        )
    operation = command["operation"]
    entity = command["entity"]
    if type(operation) is not str or type(entity) is not str:
        raise WriteError(
            "invalid_operation",
            "operation and entity must be strings",
        )
    if (operation, entity) not in SUPPORTED_OPERATIONS:
        supported = [
            {"operation": supported_operation, "entity": supported_entity}
            for supported_operation, supported_entity in sorted(SUPPORTED_OPERATIONS)
        ]
        raise WriteError(
            "unsupported_operation",
            f"Unsupported operation {operation!r} on entity {entity!r}",
            {"supported": supported},
        )
    record = command["record"]
    if not isinstance(record, dict):
        raise WriteError("invalid_record", "record must be a JSON object")
    if operation == "create":
        require_exact_keys(
            record,
            CREATE_ALERT_REQUIRED_KEYS,
            CREATE_ALERT_OPTIONAL_KEYS,
            "command.record",
        )
    else:
        require_exact_keys(
            record,
            UPDATE_ALERT_REQUIRED_KEYS,
            UPDATE_ALERT_OPTIONAL_KEYS,
            "command.record",
        )
    return operation, entity, record


def canonical_command_hash(command: dict[str, Any]) -> str:
    try:
        return command_sha256(command)
    except (TypeError, ValueError) as exc:
        raise WriteError(
            "invalid_json_number",
            "Command values must be finite strict-JSON values",
        ) from exc


def sensor_key_for_record(
    source: dict[str, Any],
    record: dict[str, Any],
) -> str:
    selectors = [
        name for name in ("sensor_code", "sensor_id") if name in record
    ]
    if len(selectors) != 1:
        raise WriteError(
            "invalid_sensor_selector",
            "Provide exactly one of sensor_code or sensor_id",
        )

    if selectors[0] == "sensor_code":
        code = record["sensor_code"]
        if type(code) is not str or not (match := SENSOR_CODE_RE.fullmatch(code)):
            raise WriteError(
                "invalid_sensor_code",
                "sensor_code must match TEL-0001",
            )
        sensor_keys = {row[0] for row in source["sensors"]}
        if code not in sensor_keys:
            raise WriteError(
                "sensor_not_found",
                f"No sensor with sensor_code {code!r}",
                {"sensor_code": code},
            )
        return code

    sensor_id = record["sensor_id"]
    if type(sensor_id) is not str:
        raise WriteError("invalid_sensor_id", "sensor_id must be a UUID string")
    try:
        canonical_id = str(uuid.UUID(sensor_id))
    except ValueError as exc:
        raise WriteError(
            "invalid_sensor_id",
            "sensor_id must be a canonical lowercase UUID",
        ) from exc
    if canonical_id != sensor_id:
        raise WriteError(
            "invalid_sensor_id",
            "sensor_id must be a canonical lowercase UUID",
        )
    namespace = uuid.UUID(source["namespace"])
    for row in source["sensors"]:
        sensor_key = row[0]
        if telemetry_build.sensor_id_from_key(namespace, sensor_key) == sensor_id:
            return sensor_key
    raise WriteError(
        "sensor_not_found",
        f"No sensor with sensor_id {sensor_id!r}",
        {"sensor_id": sensor_id},
    )


def next_manual_alert_key(source: dict[str, Any]) -> str:
    numbers = [
        telemetry_build.alert_sequence(row[0])
        for row in source["manual_alerts"]
    ]
    for entry in source["write_receipts"]:
        if entry["command"]["operation"] == "create":
            numbers.append(
                telemetry_build.alert_sequence(
                    entry["receipt"]["result"]["alert_key"]
                )
            )
    next_number = max(numbers, default=MANUAL_ALERT_CODE_START - 1) + 1
    if next_number > 999_999:
        raise WriteError(
            "manual_alert_capacity",
            "No manual alert identifiers remain in the v1 range",
        )
    return f"ALT-{next_number:06d}"


def _threshold(record: dict[str, Any]) -> float:
    threshold = record.get("threshold", 0.0)
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise WriteError("invalid_threshold", "threshold must be a number")
    if threshold < THRESHOLD_MIN or threshold > THRESHOLD_MAX:
        raise WriteError(
            "threshold_out_of_bounds",
            f"threshold must be between {THRESHOLD_MIN:g} and "
            f"{THRESHOLD_MAX:g}",
            {"minimum": THRESHOLD_MIN, "maximum": THRESHOLD_MAX},
        )
    try:
        result = float(threshold)
    except OverflowError as exc:
        raise WriteError(
            "threshold_out_of_bounds",
            f"threshold must be between {THRESHOLD_MIN:g} and "
            f"{THRESHOLD_MAX:g}",
            {"minimum": THRESHOLD_MIN, "maximum": THRESHOLD_MAX},
        ) from exc
    if not math.isfinite(result):
        raise WriteError(
            "invalid_threshold",
            "threshold must be finite",
        )
    return result


def create_alert(
    source: dict[str, Any],
    record: dict[str, Any],
) -> dict[str, Any]:
    sensor_key = sensor_key_for_record(source, record)
    alert_type = record["alert_type"]
    if type(alert_type) is not str or not TYPE_RE.fullmatch(alert_type):
        raise WriteError(
            "invalid_alert_type",
            "alert_type must be 3-40 lowercase snake_case characters",
        )
    severity = record.get("severity", "warning")
    if type(severity) is not str or severity not in SEVERITIES:
        raise WriteError(
            "invalid_severity",
            f"severity must be one of {', '.join(SEVERITIES)}",
        )
    threshold = _threshold(record)
    note = record.get("note", "Manual operator observation.")
    if (
        type(note) is not str
        or note != note.strip()
        or not NOTE_RE.fullmatch(note)
    ):
        raise WriteError(
            "invalid_note",
            "note must be 2-400 trimmed plain-text characters",
        )

    alert_key = next_manual_alert_key(source)
    source["manual_alerts"].append(
        [
            alert_key,
            sensor_key,
            alert_type,
            severity,
            threshold,
            note,
            "active",
        ]
    )
    namespace = uuid.UUID(source["namespace"])
    return {
        "alert_key": alert_key,
        "alert_code": alert_key,
        "alert_id": telemetry_build.alert_id_from_key(
            namespace, alert_key
        ),
        "sensor_key": sensor_key,
        "sensor_code": sensor_key,
        "status": "active",
    }


def update_alert(
    source: dict[str, Any],
    record: dict[str, Any],
) -> dict[str, Any]:
    code = record["alert_code"]
    if type(code) is not str or not (match := ALERT_CODE_RE.fullmatch(code)):
        raise WriteError(
            "invalid_alert_code",
            "update addresses alerts by alert_code matching ALT-260100",
        )
    row = None
    status_index = -1
    for candidate in source["anomalies"]:
        if candidate[0] == code:
            row = candidate
            status_index = 8
            break
    if row is None:
        for candidate in source["manual_alerts"]:
            if candidate[0] == code:
                row = candidate
                status_index = 6
                break
    if row is None:
        raise WriteError(
            "alert_not_found",
            f"No alert with alert_code {code!r}",
            {"alert_code": code},
        )

    status = record["status"]
    if type(status) is not str or status not in UPDATE_STATUSES:
        raise WriteError(
            "invalid_status",
            f"status must be one of {', '.join(UPDATE_STATUSES)}",
        )
    previous_status = row[status_index]
    if status not in STATUS_TRANSITIONS[previous_status]:
        allowed = sorted(STATUS_TRANSITIONS[previous_status])
        raise WriteError(
            "invalid_status_transition",
            f"Cannot transition alert {code} from {previous_status!r} "
            f"to {status!r}",
            {
                "alert_code": code,
                "from": previous_status,
                "to": status,
                "allowed": allowed,
            },
        )
    row[status_index] = status
    return {
        "alert_key": code,
        "alert_code": code,
        "previous_status": previous_status,
        "status": status,
        "changed": ["status"],
    }


HANDLERS = {
    ("create", "alerts"): create_alert,
    ("update", "alerts"): update_alert,
}


def apply_command(
    source: dict[str, Any],
    command: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    operation, entity, record = validate_command(command)
    result = HANDLERS[(operation, entity)](source, record)
    return operation, entity, result


def read_url(command_hash: str) -> str:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    match = REPOSITORY_RE.fullmatch(repository)
    if match:
        base = (
            f"https://{match.group('owner')}.github.io/"
            f"{match.group('name')}/"
        )
    else:
        base = DISTRIBUTION_BASE
    return f"{base}api/v1/alerts.json?receipt={command_hash}"


def _validate_source(source: dict[str, Any]) -> None:
    try:
        telemetry_build.validate_source(source)
    except telemetry_build.BuildError as exc:
        raise WriteError("invalid_source", str(exc)) from exc


def validate_issue_identity(identity: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(identity, dict) or set(identity) != ISSUE_IDENTITY_KEYS:
        raise WriteError(
            "invalid_issue_identity",
            "Immutable repository and issue identity fields are required",
        )
    if (
        type(identity["repository_id"]) is not int
        or identity["repository_id"] != REPOSITORY_ID
        or identity["repository_node_id"] != REPOSITORY_NODE_ID
    ):
        raise WriteError(
            "repository_identity_mismatch",
            "Event repository identity does not match this simulator",
        )
    if (
        type(identity["issue_number"]) is not int
        or identity["issue_number"] < 1
    ):
        raise WriteError(
            "invalid_issue_number",
            "issue_number must be a positive integer",
        )
    issue_node_id = identity["issue_node_id"]
    if (
        not isinstance(issue_node_id, str)
        or NODE_ID_RE.fullmatch(issue_node_id) is None
    ):
        raise WriteError(
            "invalid_issue_identity",
            "issue_node_id must be a non-empty immutable node ID",
        )
    return identity


def process(
    command: dict[str, Any],
    issue_identity: dict[str, Any],
    source_path: Path = SOURCE_PATH,
    *,
    persist: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply one issue command, returning the original or replay receipt."""
    identity = validate_issue_identity(issue_identity)
    issue_number = identity["issue_number"]
    operation, entity, _record = validate_command(command)
    command_hash = canonical_command_hash(command)
    source = load_json(source_path)
    _validate_source(source)

    if not dry_run:
        for entry in source["write_receipts"]:
            same_node = (
                entry["repository_id"] == identity["repository_id"]
                and entry["repository_node_id"]
                == identity["repository_node_id"]
                and entry["issue_node_id"] == identity["issue_node_id"]
            )
            if not same_node and entry["issue_number"] != issue_number:
                continue
            if same_node and (
                entry["command_sha256"] == command_hash
                and entry["command"] == command
                and entry["issue_number"] == issue_number
            ):
                replay = copy.deepcopy(entry["receipt"])
                replay["changed"] = False
                replay["replayed"] = True
                return replay
            raise WriteError(
                "issue_command_conflict",
                "This issue already has a receipt for a different command",
                {
                    "issue_number": issue_number,
                    "issue_node_id": identity["issue_node_id"],
                    "existing_command_sha256": entry["command_sha256"],
                },
            )

    _operation, _entity, result = apply_command(source, command)
    identifier = receipt_id(
        identity["repository_id"],
        identity["repository_node_id"],
        identity["issue_node_id"],
        command_hash,
    )
    receipt = {
        "schema": RECEIPT_SCHEMA,
        "ok": True,
        "receipt_id": identifier,
        "repository_id": identity["repository_id"],
        "repository_node_id": identity["repository_node_id"],
        "issue_node_id": identity["issue_node_id"],
        "issue_number": issue_number,
        "command_sha256": command_hash,
        "operation": operation,
        "entity": entity,
        "changed": True,
        "replayed": False,
        "result": result,
        "read_url": read_url(identifier),
    }
    if dry_run:
        return receipt
    source["write_receipts"].append(
        {
            "repository_id": identity["repository_id"],
            "repository_node_id": identity["repository_node_id"],
            "issue_node_id": identity["issue_node_id"],
            "issue_number": issue_number,
            "command_sha256": command_hash,
            "command": copy.deepcopy(command),
            "receipt": copy.deepcopy(receipt),
        }
    )
    _validate_source(source)
    if persist:
        atomic_save_json(source_path, source)
    return receipt


def command_from_event(
    event: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    if event.get("action") != "labeled":
        raise WriteError(
            "invalid_event",
            "Only an issue labeled event can process a write",
        )
    label = event.get("label")
    if not isinstance(label, dict) or label.get("name") != APPROVAL_LABEL:
        raise WriteError(
            "approval_required",
            f"Event label must be exactly {APPROVAL_LABEL!r}",
        )
    issue = event.get("issue")
    if not isinstance(issue, dict) or issue.get("state") != "open":
        raise WriteError("invalid_issue", "Write issue must be open")
    repository = event.get("repository")
    if (
        not isinstance(repository, dict)
        or repository.get("id") != REPOSITORY_ID
        or repository.get("node_id") != REPOSITORY_NODE_ID
    ):
        raise WriteError(
            "repository_identity_mismatch",
            "Event repository ID and node ID do not match this simulator",
        )
    issue_number = issue.get("number")
    if type(issue_number) is not int or issue_number < 1:
        raise WriteError(
            "invalid_issue_number",
            "Event issue number must be a positive integer",
        )
    title = issue.get("title")
    if not isinstance(title, str) or not (
        title == TITLE_PREFIX or title.startswith(f"{TITLE_PREFIX} ")
    ):
        raise WriteError(
            "invalid_title",
            f"Issue title must begin with {TITLE_PREFIX!r}",
        )
    identity = validate_issue_identity(
        {
            "repository_id": repository["id"],
            "repository_node_id": repository["node_id"],
            "issue_node_id": issue.get("node_id"),
            "issue_number": issue_number,
        }
    )
    return identity, extract_command(issue.get("body"))


def _write_step_outputs(payload: dict[str, Any]) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as handle:
        handle.write(f"ok={'true' if payload.get('ok') else 'false'}\n")
        handle.write(
            f"changed={'true' if payload.get('changed') else 'false'}\n"
        )
        handle.write(
            f"replayed={'true' if payload.get('replayed') else 'false'}\n"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--event-path")
    parser.add_argument("--test", help="strictly parse and dry-run a command")
    parser.add_argument("--issue-number", type=int, default=1)
    args = parser.parse_args()

    issue_identity: dict[str, Any] | None = None
    command_hash: str | None = None
    try:
        if args.test is not None:
            command = parse_json(args.test, "Command")
            if not isinstance(command, dict):
                raise WriteError(
                    "invalid_command",
                    "Command must be a JSON object",
                )
            issue_identity = {
                "repository_id": REPOSITORY_ID,
                "repository_node_id": REPOSITORY_NODE_ID,
                "issue_node_id": f"TEST_{args.issue_number}",
                "issue_number": args.issue_number,
            }
            command_hash = canonical_command_hash(command)
            payload = process(
                command,
                issue_identity,
                persist=False,
                dry_run=True,
            )
        else:
            event_path = Path(
                args.event_path or os.environ["GITHUB_EVENT_PATH"]
            )
            event = load_json(event_path)
            issue_identity, command = command_from_event(event)
            command_hash = canonical_command_hash(command)
            payload = process(command, issue_identity)
        exit_code = 0
    except WriteError as exc:
        payload = exc.payload(issue_identity, command_hash)
        exit_code = 1
    except Exception as exc:
        error = WriteError(
            "internal_error",
            "Write processing failed safely before publication",
            {"type": type(exc).__name__},
        )
        payload = error.payload(issue_identity, command_hash)
        exit_code = 1

    try:
        _write_step_outputs(payload)
    except OSError:
        payload = WriteError(
            "output_error",
            "Write processing completed locally, but workflow output failed",
        ).payload(issue_identity, command_hash)
        exit_code = 1
    print(
        json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=True,
            indent=2,
            sort_keys=True,
        )
    )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
