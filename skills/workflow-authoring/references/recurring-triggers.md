# Recurring Triggers

Use these exact fields:

- `trigger_kind="RECURRING"`
- five-field cron in `schedule`
- numeric day-of-week values (`0` for Sunday through `6` for Saturday); use `1-5` for weekdays
- exact IANA name in `timezone`
- `run_immediately=true` only when the user explicitly wants a run as soon as the workflow launches

Do not send event fields. Set outer `object_type="schedule"` or omit it and let the API use its schedule object type.

| Intent | Cron |
|---|---|
| Weekdays at 09:00 | `0 9 * * 1-5` |
| Mondays at 08:30 | `30 8 * * 1` |
| First day of each month at 07:00 | `0 7 1 * *` |
| Every six hours | `0 */6 * * *` |

The timezone defines the cron's wall-clock time. Do not convert local time to UTC while also sending the local
timezone. Ask rather than inferring a timezone from a country, email domain, or UTC offset.

After create or trigger update, call `get_automation` and verify the fixed trigger key `agent-automation-trigger` has:

- `type="SCHEDULE"`
- the exact schedule and timezone
- `triggerConfig.kind="RECURRING"`
- the requested `triggerConfig.runImmediately`
- `deduplication="always"`

Keep the automation unlaunched if readback differs.

`run_automation_now` supports recurring schedule triggers only. It executes the current workflow and may call its
configured tools; it is not a preview.
