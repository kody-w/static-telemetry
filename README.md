# Static Telemetry

**Deterministic, zero-dependency industrial sensor telemetry served as static JSON.**

Static Telemetry is an independently authored simulator of an industrial sensor network for
the shared **Aster Lane Office Systems** fictional world. It publishes a sensor registry, an
alert feed, and seven days of 15-minute time series per sensor as read-only JSON on GitHub
Pages — plus a GitHub-Issues Write API for manual alert observations.

Every sensor carries stable synthetic join keys matching the companion
[Static Dynamics 365](https://kody-w.github.io/static-dynamics-365/) fixture:

- **Asset-mounted sensors** (18) reuse the fixture's `msdyn_customerassetid` and asset name
  from `msdyn_customerassets.json`, so an agent can join
  telemetry ↔ CRM customer asset ↔ work order.
- **Site sensors** (3) monitor equipment at accounts that have no registered customer asset in
  the CRM fixture (industrial gear outside the office-equipment registry). They join by the
  matching `accountid` plus the CRM case ticket (`crm_case`) their story belongs to.

**Live API:** https://kody-w.github.io/static-telemetry/

## Quickstart

Requirements: Python 3.11+. There is nothing to install.

```sh
python3 build.py --check
python3 -m unittest discover -s tests -p 'test_*.py'
python3 -m http.server --directory site 8000
```

Open <http://localhost:8000/>. To regenerate committed fixtures after editing
`data/source.json`, run `python3 build.py`.

The build uses Python's standard library, a fixed UTC epoch, UUIDv5 identifiers, canonical
sorted JSON, and no wall clock or randomness. Every reading value is a pure function of
sin/cos daily and weekly waves plus a SHA-256 jitter keyed on `(sensor_id, point index)`,
so two builds are byte-identical — CI fails on any drift. Sensor and alert identity derives
from immutable authored keys rather than list position, and tests prove reorder/insertion
stability. Cadence is pinned to exactly 15 minutes, 672 points, and seven days.

[`registry.json`](registry.json) is the machine-readable root contract. The identical hosted
copy conforms to the closed shared
[`static-simulator-registry-1.0.schema.json`](static-simulator-registry-1.0.schema.json)
with profile `static-telemetry/1.0`. It distinguishes semantic media types from actual Pages
(`application/json; charset=utf-8`) and raw GitHub (`text/plain; charset=utf-8`) responses,
using `application/schema+json; charset=utf-8` for schema semantics. It inventories every
schema/contract except the two registry copies.

## Fixture example

```sh
curl 'https://kody-w.github.io/static-telemetry/api/v1/sensors.json'
```

```js
const sensors = await fetch("https://kody-w.github.io/static-telemetry/api/v1/sensors.json")
  .then(r => r.json());
const spindle = sensors.value.find(s => s.sensor_type === "spindle_vibration");
const series = await fetch(`https://kody-w.github.io/static-telemetry/api/v1/${spindle.readings_url}`)
  .then(r => r.json());
// series = { sensor_id, unit: "mm/s", interval_minutes: 15, points: [{ t, v }, ...672] }
```

## Seeded anomaly windows

Three deterministic anomaly windows are baked into the series and surfaced as alerts in
`api/v1/alerts.json`. Each matches a case in the companion Static Dynamics 365 fixture, so
the same synthetic story is visible from both APIs:

| Alert | Sensor | Story | CRM case | Window (UTC) |
| --- | --- | --- | --- | --- |
| `ALT-260100` vibration_spike (critical) | `TEL-0019` spindle_vibration, Granite Peak Manufacturing, Line 3 machining cell | Line three unplanned downtime from spindle vibration | `CAS-260132` | 2026-01-12 21:00 → 2026-01-13 03:45 |
| `ALT-260101` temperature_excursion (critical) | `TEL-0020` case_temperature, Harbor Lights Grocery, aisle four refrigeration case | Cold chain excursion; the aisle-four alarm case was itself written via the Static Dynamics 365 Write API | `CAS-260138` | 2026-01-14 08:00 → 2026-01-14 13:45 |
| `ALT-260102` load_fault (warning) | `TEL-0021` feeder_load, Prairie Wind Energy Cooperative, substation feeder seven | Substation feeder fault flagged in telemetry export | `CAS-260128` | 2026-01-10 21:30 → 2026-01-11 04:15 |

Outside its window, each of these sensors stays below its alert threshold; inside the window,
the series ramps past it (peaks are recorded on the alert as `peak_value`). The tests pin
this: baseline max below threshold, in-window peak above it.

## Write API

Writes are public GitHub Issues and require a GitHub account. Open an issue titled `[TEL] ...`
whose body contains exactly one line equal to ` ```json ` and one later line equal to
` ``` `, with no whitespace or other fence lines. Opening or editing an issue never executes
it. A repository
collaborator with write, maintain, or admin access must apply the exact `write-approved`
label; the workflow independently verifies that labeling actor before processing.

**Privacy and licensing warning:** issue titles, bodies, command values, receipts, and
rejections are public and retained by GitHub. Submit synthetic operational data only—never
personal data, credentials, secrets, confidential information, or production identifiers.
An accepted observation is committed to this public repository and distributed under its
[MIT License](LICENSE).

After approval, the workflow refreshes `main`, validates and records the canonical command,
rebuilds deterministically, runs the test gate, verifies the exact pushed commit, and waits
for Pages deployment. Publication typically takes 1–5 minutes; CDN or client caches can take
longer. The receipt includes a cache-busted `alerts.json?receipt=...` URL. Replaying the same
immutable repository/issue node identity and canonical command returns the persisted receipt
without creating another alert. Replay validation also checks the ledger's final status
against the current source alert.

Create a manual alert observation:

```json
{
  "schema": "telemetry-write/1.0",
  "operation": "create",
  "entity": "alerts",
  "record": {
    "sensor_code": "TEL-0020",
    "alert_type": "door_open_drift",
    "severity": "warning",
    "threshold": 8.0,
    "note": "Door left open during restock; case temperature drifting."
  }
}
```

Acknowledge or close an active alert:

```json
{
  "schema": "telemetry-write/1.0",
  "operation": "update",
  "entity": "alerts",
  "record": { "alert_code": "ALT-260100", "status": "acknowledged" }
}
```

v1 scope: `create alerts` and `update alerts` (status only). Status moves forward only:
`active → acknowledged → closed` or `active → closed`; closed alerts are terminal. Everything
else is rejected with a structured error. Sensors and their series are authored truth and
change only by pull request. Manual observations use an independent `ALT-900001` code range,
so seeded anomaly insertion cannot renumber them. Notes with leading/trailing whitespace are
rejected. See [API.md](API.md) for the full endpoint, approval, schema, receipt, and rejection
reference.

## Repository layout

```text
.github/workflows/       CI, Pages deployment, Issues Write API
data/source.json         compact authored truth plus persistent write-receipt ledger
site/                    deployable root — index.html plus generated api/v1/ JSON
site/api/v1/             sensors.json, alerts.json, readings/<sensor_id>.json
site/api/v1/schemas/     write command, receipt, and rejection JSON Schemas
static-simulator-registry-1.0.schema.json
                         shared closed registry schema (identical site copy)
scripts/                 Write API issue processor
tests/                   stdlib unittest suite
build.py                 standard-library deterministic generator
registry.json            generated machine-readable distribution registry
API.md                   endpoint and write-command reference
```

## Disclaimer

Independently authored simulator; all records are synthetic; customer domains use
`.example`, phones use reserved 555 numbers; generic industrial-telemetry JSON shapes;
not affiliated with, endorsed by, or claiming parity with any vendor. The Aster Lane
Office Systems world, its accounts, assets, and case tickets are fictional fixtures shared
with the Static Dynamics 365 simulator.

## License

Released under the [MIT License](LICENSE).
