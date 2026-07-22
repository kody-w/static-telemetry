# Static Telemetry — API reference

Base URL: `https://kody-w.github.io/static-telemetry/`

All read endpoints are static JSON generated deterministically from `data/source.json`.
All timestamps are canonical UTC with millisecond precision (`YYYY-MM-DDTHH:MM:SS.mmmZ`).
All identifiers are UUIDv5 of `static-telemetry/<entity>/<index>` under the source namespace.

## Read endpoints

| Endpoint | Shape | Notes |
| --- | --- | --- |
| `api/v1/sensors.json` | `{"count": N, "value": [sensor...]}` | Sensor registry |
| `api/v1/alerts.json` | `{"count": N, "value": [alert...]}` | Seeded anomalies + manual observations |
| `api/v1/readings/<sensor_id>.json` | series object | 672 points, 15-minute interval, 7 days |

### Sensor record

| Field | Type | Notes |
| --- | --- | --- |
| `sensor_id` | uuid | UUIDv5, stable |
| `sensor_code` | string | `TEL-0001` ... positional |
| `sensor_type` | string | e.g. `spindle_vibration`, `case_temperature`, `feeder_load`, `fuser_temperature` |
| `unit` | string | `C`, `mm/s`, `%`, `%RH`, `W` |
| `mount` | string | `asset` (CRM customer asset) or `site` (account site, no CRM asset record) |
| `asset_id` | uuid or null | REAL `msdyn_customerassetid` from Static Dynamics 365; null for site sensors |
| `asset_name` | string | CRM asset name, or the site equipment label |
| `account_id` | uuid | REAL `accountid` from Static Dynamics 365 |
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
  "sensor_id": "...", "sensor_code": "TEL-0019", "sensor_type": "spindle_vibration",
  "unit": "mm/s", "asset_id": null, "asset_name": "CNC spindle S-300",
  "account_id": "c26e018e-...", "account_name": "Granite Peak Manufacturing",
  "interval_minutes": 15,
  "points": [ { "t": "2026-01-08T12:00:00.000Z", "v": 3.02 }, ... ]
}
```

### Alert record

| Field | Type | Notes |
| --- | --- | --- |
| `alert_id` | uuid | UUIDv5, stable |
| `alert_code` | string | `ALT-260100` ... positional |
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

Open an issue titled `[TEL] <anything>` on `kody-w/static-telemetry` whose body contains one
fenced ` ```json ` block. Schema is always `"telemetry-write/1.0"`. The workflow answers with
a receipt comment and closes the issue.

| Operation | Entity | Record fields |
| --- | --- | --- |
| `create` | `alerts` | `sensor_code` (`TEL-xxxx`) or `sensor_id`; `alert_type` (snake_case); optional `severity` (`info`/`warning`/`critical`, default `warning`), `threshold` (number, default 0), `note` (2-400 chars) |
| `update` | `alerts` | `alert_code` (`ALT-xxxxxx`); `status` = `acknowledged` or `closed` |

Everything else — deleting alerts, reopening alerts, creating or mutating sensors, touching
readings — is rejected with an explanatory error. Sensors and series change only by pull
request because they are authored truth.

## Determinism contract

- `python3 build.py --check` rebuilds everything in memory and fails on any byte difference
  against the committed files.
- Values: `v = base + daily*sin(2π·minute_of_day/1440 + φ) + weekly*cos(2π·i/672 + φ/2) +
  jitter·h(sensor_id, i)` where `h` maps SHA-256 to [-1, 1] and `φ` derives from the sensor id.
  Anomaly windows add `magnitude·sin(π·progress)`. Rounded to 2 decimals, clamped per type.
- No wall clock, no randomness, no network at build time.
