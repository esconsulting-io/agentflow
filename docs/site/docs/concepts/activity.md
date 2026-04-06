# Activity Timeline

The Activity Timeline provides a **unified view of all communications** — emails and meetings — for a specific CRM account or contact. Instead of querying email and calendar systems separately, get a single chronological feed for account review, call prep, or relationship analysis.

## Usage

```bash
POST /api/activity/timeline
{
  "account_id": "001ABC123",
  "days": 90,
  "limit": 50,
  "types": ["email", "meeting"]
}
```

### Parameters

| Parameter | Type | Required | Description |
|---|---|---|---|
| `account_id` | `string` | One of `account_id` or `contact_id` | CRM account ID |
| `contact_id` | `string` | One of `account_id` or `contact_id` | CRM contact ID |
| `days` | `integer` | No | Lookback window (1–365, default: 90) |
| `limit` | `integer` | No | Max items to return |
| `offset` | `integer` | No | Pagination offset |
| `types` | `array` | No | Filter by type: `["email"]`, `["meeting"]`, or both (default) |

### Response

```json
{
  "items": [
    {
      "type": "email",
      "subject": "Re: Q3 Renewal Discussion",
      "snippet": "Thanks for the updated pricing...",
      "timestamp": "2026-01-14T15:30:00Z",
      "recipients": ["sarah@acme.com", "john@acme.com"],
      "direction": "outbound"
    },
    {
      "type": "meeting",
      "subject": "Quarterly Business Review",
      "timestamp": "2026-01-10T14:00:00Z",
      "end_time": "2026-01-10T15:00:00Z",
      "attendees": ["sarah@acme.com", "csm@yourcompany.com"]
    }
  ],
  "total": 23
}
```

The timeline merges data from connected email and calendar integrations, resolves CRM entity relationships, and sorts everything chronologically. Agents use this data for account research, call preparation, and relationship context.