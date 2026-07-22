---
name: Synthetic telemetry write
about: Propose a manual alert observation for maintainer approval
title: "[TEL] "
labels: []
assignees: []
---

> **Public data and license notice:** This issue, its command, and its receipt are public and
> retained by GitHub. Submit synthetic operational data only—never personal data, production
> identifiers, credentials, secrets, or confidential information. Accepted content is
> committed and distributed under the repository's MIT License.
>
> GitHub authentication is required to open this issue. Opening or editing it does not execute
> a write. A collaborator with write, maintain, or admin access must apply the exact
> `write-approved` label, and the workflow verifies that labeling actor.

Replace the example values below. Keep the opening line exactly ` ```json ` and the closing
line exactly ` ``` `, without indentation or trailing spaces.

```json
{
  "schema": "telemetry-write/1.0",
  "operation": "create",
  "entity": "alerts",
  "record": {
    "sensor_code": "TEL-0001",
    "alert_type": "manual_check",
    "severity": "warning",
    "threshold": 0,
    "note": "Synthetic operator observation."
  }
}
```
