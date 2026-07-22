# Static Telemetry — API reference

Base URL: `https://kody-w.github.io/static-telemetry/`

All read endpoints are static JSON generated deterministically from `data/source.json`.
All timestamps are canonical UTC with millisecond precision (`YYYY-MM-DDTHH:MM:SS.mmmZ`).
Sensor and alert IDs/codes derive from immutable authored `sensor_key` and `alert_key`
values, never array position. Reordering or inserting authored rows does not change existing
identity.
All operational records and cross-system identifiers are synthetic fixtures.

The versioned [registry](https://kody-w.github.io/static-telemetry/registry.json) is the
machine-readable entry point. It conforms to
[`static-simulator-registry-1.0.schema.json`](https://kody-w.github.io/static-telemetry/static-simulator-registry-1.0.schema.json)
with profile `static-telemetry/1.0`. Media fields distinguish semantic JSON/JSON Schema from
actual GitHub Pages `application/json; charset=utf-8` and raw GitHub
`text/plain; charset=utf-8` responses; schema semantics are
`application/schema+json; charset=utf-8`.

## Read endpoints

| Endpoint | Shape | Notes |
| --- | --- | --- |
| `api/v1/sensors.json` | `{"count": N, "value": [sensor...]}` | Sensor registry |
| `api/v1/alerts.json` | `{"count": N, "value": [alert...]}` | Seeded anomalies + manual observations, newest first |
| `api/v1/readings/<sensor_id>.json` | series object | 672 points, 15-minute interval, 7 days |

### Sensor record

| Field | Type | Notes |
| --- | --- | --- |
| `sensor_key` | string | immutable authored key, e.g. `TEL-0001` |
| `sensor_id` | uuid | UUIDv5-derived from `sensor_key`, stable |
| `sensor_code` | string | public code derived from `sensor_key` |
| `sensor_type` | string | e.g. `spindle_vibration`, `case_temperature`, `feeder_load`, `fuser_temperature` |
| `unit` | string | `C`, `mm/s`, `%`, `%RH`, `W` |
| `mount` | string | `asset` (CRM customer asset) or `site` (account site, no CRM asset record) |
| `asset_id` | uuid or null | Fixture `msdyn_customerassetid` matching Static Dynamics 365; null for site sensors |
| `asset_name` | string | CRM asset name, or the site equipment label |
| `account_id` | uuid | Fixture `accountid` matching Static Dynamics 365 |
| `account_name` | string | CRM account name |
| `product_name` | string or null | CRM product for asset mounts |
| `site_label` | string or null | site mounts only |
| `crm_case` | string or null | `CAS-xxxxxx` ticket in the CRM (site sensors) |
| `interval_minutes` | int | 15 |
| `points` | int | 672 |
| `window_start` / `window_end` | datetime | series coverage |
| `readings_url` | string | relative to `api/v1/` |
| `status` | string | `active` |

### Series object (`readings/<sensor_id>.json`)

```json
{
  "sensor_key": "TEL-0019", "sensor_id": "...", "sensor_code": "TEL-0019",
  "sensor_type": "spindle_vibration",
  "unit": "mm/s", "asset_id": null, "asset_name": "CNC spindle S-300",
  "account_id": "c26e018e-...", "account_name": "Granite Peak Manufacturing",
  "interval_minutes": 15,
  "points": [ { "t": "2026-01-08T12:00:00.000Z", "v": 3.02 }, ... ]
}
```

### Alert record

| Field | Type | Notes |
| --- | --- | --- |
| `alert_key` | string | immutable authored key; manual range starts at `ALT-900001` |
| `alert_id` | uuid | UUIDv5-derived from `alert_key`, stable |
| `alert_code` | string | public code derived from `alert_key` |
| `title` | string | |
| `alert_type` | string | e.g. `vibration_spike`, `temperature_excursion`, `load_fault` |
| `severity` | string | `info`, `warning`, `critical` |
| `status` | string | `active`, `acknowledged`, `closed` |
| `source` | string | `seeded-anomaly` or `manual-observation` |
| `sensor_id` / `sensor_code` | | linked sensor |
| `unit`, `threshold`, `peak_value` | | peak is the deterministic in-window series max (null for manual) |
| `window_start` / `window_end` | datetime or null | inclusive window bounds (null for manual) |
| `asset_id`, `asset_name`, `account_id`, `account_name` | | CRM join keys |
| `crm_case` | string or null | matching Static Dynamics 365 case ticket |
| `created_on` | datetime | derived from the fixed epoch |
| `note` | string or null | manual observations |

## Write API (GitHub Issues)

GitHub authentication is required. Open a **public** issue titled `[TEL] <anything>` on
`kody-w/static-telemetry` whose body contains exactly one line equal to ` ```json ` and one
later line equal to ` ``` `, with no whitespace or other fence lines. Schema is always
`"telemetry-write/1.0"`.

Opening or editing the issue does not run a write. A collaborator with write, maintain, or
admin permission must add the exact `write-approved` label, and the workflow verifies that
labeling actor's current permission. Commands, receipts, and rejections remain public.

> **Privacy and licensing:** submit synthetic operational data only. Never include personal
> data, production identifiers, credentials, secrets, or confidential information. GitHub
> retains issue content. An accepted observation is committed publicly and distributed under
> this repository's MIT License.

| Operation | Entity | Record fields |
| --- | --- | --- |
| `create` | `alerts` | exactly one of `sensor_code` (`TEL-xxxx`, the stable sensor key) or `sensor_id`; `alert_type` (snake_case); optional `severity` (`info`/`warning`/`critical`, default `warning`), finite `threshold` from -1,000,000 through 1,000,000 (default 0), `note` (2-400 plain-text chars; leading/trailing whitespace is rejected) |
| `update` | `alerts` | `alert_code` (`ALT-xxxxxx`); `status` = `acknowledged` or `closed` |

Everything else — deleting alerts, reopening alerts, creating or mutating sensors, touching
readings — is rejected with an explanatory error. Sensors and series change only by pull
request because they are authored truth. Every object uses exact keys; unknown or duplicate
keys, multiple fences, non-standard JSON constants, and non-finite numbers are rejected.
IDs and codes cannot be supplied or changed.
Manual alert keys/codes use the independent `ALT-900001` range and never depend on the
number or order of seeded anomalies.

Allowed status transitions are `active → acknowledged`, `active → closed`, and
`acknowledged → closed`. Closed alerts are terminal. Replaying the same issue and canonical
command returns its persisted receipt and does not mutate data again; the same issue cannot
later carry a different command.

The workflow refreshes `main`, validates and tests the generated state, verifies the exact
pushed commit, and waits for the matching Pages deployment before posting success. Typical
end-to-end latency is 1–5 minutes, with possible additional CDN/client cache delay. Successful
receipts contain a cache-busted `alerts.json?receipt=<receipt_id>` URL.

### Published JSON Schemas

| Contract | Schema |
| --- | --- |
| Command | [`api/v1/schemas/write-command.json`](https://kody-w.github.io/static-telemetry/api/v1/schemas/write-command.json) |
| Success receipt | [`api/v1/schemas/write-receipt.json`](https://kody-w.github.io/static-telemetry/api/v1/schemas/write-receipt.json) |
| Rejection | [`api/v1/schemas/write-rejection.json`](https://kody-w.github.io/static-telemetry/api/v1/schemas/write-rejection.json) |

Success uses schema `"telemetry-write-receipt/1.0"` and includes immutable repository
ID/node ID and issue `node_id`, `receipt_id`, `issue_number`, canonical `command_sha256`,
operation/entity, `changed`, `replayed`, a typed result, and `read_url`. The ledger validates
its final receipt status against the current alert row before accepting a replay. Rejections
use `"telemetry-write-rejection/1.0"` and an
`error` object with stable `code`, human-readable `message`, and optional structured
`details`.

## Determinism contract

- `python3 build.py --check` rebuilds everything in memory and fails on any byte difference
  against the committed files.
- Values: `v = base + daily*sin(2π·minute_of_day/1440 + φ) + weekly*cos(2π·i/672 + φ/2) +
  jitter·h(sensor_id, i)` where `h` maps SHA-256 to [-1, 1] and `φ` derives from the sensor id.
  Anomaly windows add `magnitude·sin(π·progress)`. Rounded to 2 decimals, clamped per type.
- No wall clock, no randomness, no network at build time.
- The cadence is exactly 15 minutes, 672 points, and seven days; every adjacent timestamp is
  checked.
- Sensor and alert IDs/codes derive from immutable authored keys before the public alert feed
  is sorted newest-first, so reorder/insertion changes do not alter identity.
- Every generated JSON file under `site/api/` is tracked; regeneration removes recursively
  stale JSON artifacts, and `--check` rejects them.
