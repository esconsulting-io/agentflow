# Event Triggers

## Resolve The Live Event

The API owns event identity. If the user supplied an exact `source.event_type`, call
`list_automation_events(event_id="<source.event_type>")`; otherwise call `list_automation_events()` and resolve the
intended event from the returned catalog. Stop if the requested event is absent or ambiguous.

Require `entry_trigger` in `supported_surfaces`, then copy only `source` and `event_type` into `event_config`. Use
`object_types` to choose the outer object type. Goal-wait fields are not automation trigger fields.

## Event Configuration

```json
{
  "source": "<exact source>",
  "eventType": "<exact event type>",
  "scope": "<optional exact routing scope>",
  "options": {"<source-specific option>": "<value>"},
  "conditions": [
    {"field": "<field>", "operator": "<operator>", "value": "<expected>"}
  ]
}
```

- Preserve exact case and spelling when mapping catalog `event_type` to `eventType`.
- Set the outer `object_type` to a compatible catalog object type. When the catalog returns `*`, require an exact
  object type instead of inferring one.
- Omit unused `scope`, `options`, and `conditions`; do not send empty or guessed structures.
- Conditions are a flat AND list, not the nested goal-wait filter AST.
- Keep source-specific fields under `options`; top-level `channels`, `includeThreadReplies`, or `triggerEmojis` are
  ignored by the runtime.

## Current Event Semantics

This table supplies entry-trigger semantics that the current catalog does not expose. The live lookup still owns event
identity and object compatibility; stop if it disagrees with the table.

| Event | Outer object type | Scope | Options |
|---|---|---|---|
| `syncly.field_changed` | Explicit affected object type | Optional field ID | Optional `fieldName`, `fieldLabel` |
| `syncly.engagement_score_changed` | `accounts` | Omit | Omit |
| `syncly.meeting_transcript_ready` | `meetings` | Omit | Omit |
| `mail.email_received` | `emails` | Optional `google` or `microsoft` | Omit |
| `mail.email_sent` | `emails` | Optional `google` or `microsoft` | Omit |
| `calendar.event_created` | `events` | Optional `google` or `microsoft` | Omit |
| `calendar.event_updated` | `events` | Optional `google` or `microsoft` | Omit |
| `calendar.event_canceled` | `events` | Optional `google` or `microsoft` | Omit |
| `slack.message_posted` | `slack` | Omit | Required `channels`; optional `includeThreadReplies` |
| `slack.reaction_added` | `slack` | Omit | Required `channels`; optional `triggerEmojis` |
| `slack.agent_mentioned` | `slack` | Omit | Required `channels` |

### Syncly Field Changes

For `syncly.field_changed`, outer `object_type` is required. When the user selects a field, use its backend identifier
for both `scope` and `options.fieldName`; `fieldLabel` is display text only. Omit all three to listen to every tracked
field, and state that breadth during review.

```json
{
  "source": "syncly",
  "eventType": "field_changed",
  "scope": "renewal_date",
  "options": {
    "fieldName": "renewal_date",
    "fieldLabel": "Renewal date"
  }
}
```

### Mail And Calendar

Use `scope="google"` or `scope="microsoft"` only when the user restricts the provider. Omit scope to listen to every
connected provider. Do not store display labels such as `Gmail`, `Outlook`, or `Google Calendar` as scope values.
`meeting_transcript_ready` uses source `syncly`, not `calendar`.

### Slack

Require at least one exact channel or DM ID. The API does not currently enforce this; omission listens across every
Slack channel visible to the integration. Store multiple IDs as one comma-separated `options.channels` string with no
spaces.

```json
{
  "source": "slack",
  "eventType": "reaction_added",
  "options": {
    "channels": "C01234567",
    "triggerEmojis": "eyes,white_check_mark"
  }
}
```

- Resolve channel IDs from current Slack data or ask; never derive an ID from `#channel-name`.
- `includeThreadReplies` applies only to `message_posted`; omit or set false to ignore replies.
- `triggerEmojis` applies only to `reaction_added` and contains comma-separated canonical names without colons.

Slack runtime input uses `primary_object.properties`:

- `message_posted`: `channel`, `user`, `text`, `ts`, `thread_ts`, and `is_thread_reply`.
- `reaction_added`: `channel`, `user`, `reaction`, and `message_ts`; it does not contain message text.
- `agent_mentioned`: `channel`, `user`, `text`, `ts`, and `thread_ts`.

When a reaction workflow needs the exact message, select `get_slack_channel_history` and fetch it with
`channel_id=channel`, `oldest=message_ts`, `latest=message_ts`, `inclusive=true`, and `limit=1`. Require the returned
message `ts` to equal `message_ts`; fail rather than use another history result.

## Conditions

Only add conditions when an exact event producer contract supplies the fields. The API accepts opaque JSON and can
persist unusable conditions, so do not invent property paths from display labels.

- Each object has exactly `field`, `operator`, and `value`; all objects are ANDed.
- Supported comparison operators: `eq`, `neq`, `gt`, `gte`, `lt`, `lte`, `contains`, `not_contains`, `changed_to`,
  `changed_from`.
- Supported field-change fields: `new_value`, `old_value`, `delta`.
- Range operators require numeric state. `changed_to` and `changed_from` compare previous with current state.

## Verify Readback

After create or trigger update, call `get_automation` and verify `agent-automation-trigger` has:

- `type="EVENT"`
- `triggerConfig.kind="EVENT"`
- exact source, event type, object type, scope, options, and conditions
- `deduplication="once_per_object"`

Keep the automation unlaunched if readback differs.
