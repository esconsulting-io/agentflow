# Batch

The `Batch` class supports two modes of bulk processing: **sync completions** for immediate results on small-to-medium datasets, and **async batches** for large-scale background jobs.

## Sync completions

Sync methods process items in-memory and return results directly. Use these for datasets that fit in a single request.

### Labeling

```python
import agentflow as af

payload = {
    "items": [
        "The product is amazing, love the new features",
        "Terrible support experience, waited 3 hours",
        "It's okay, nothing special",
    ],
    "categories": ["positive", "negative", "neutral"],
}

results = await af.Batch.label(payload)
# [{"label": "positive", "confidence": 0.95}, ...]
```

### Extracting

```python
payload = {
    "items": [
        "Acme reported $1.5M ARR in 2024",
        "Globex reported $2.1M ARR in 2025",
    ],
    "schema": {
        "company": "string",
        "revenue": "number",
        "year": "integer",
    },
}

results = await af.Batch.extract(payload)
# [{"company": "Acme", "revenue": 1500000.0, "year": 2024}, ...]
```

### Summarizing

```python
payload = {
    "items": [
        "The customer praised onboarding and product reliability.",
        "The customer requested improved reporting exports.",
    ]
}
results = await af.Batch.summarize(payload)
# [{"summary": "Customer praises new features..."}, ...]
```

### Enriching

```python
payload = {
    "items": [
        "Great product, support response was fast.",
        "Need better analytics exports for leadership review.",
    ],
    "fields": ["sentiment", "language", "topic"],
}
results = await af.Batch.enrich(payload)
# [{"sentiment": "positive", "language": "en", "topic": "product"}, ...]
```

### Generic operation

```python
payload = {
    "items": [
        "Please prepare renewal pricing options",
        "The dashboard export is timing out",
    ],
    "operation": "classify",
    "instructions": "Classify each item by department: sales, support, engineering",
}

results = await af.Batch.run(payload)
```

## Async batches

For large datasets, submit an async batch job and poll for results.

### Submitting a batch

```python
batch = await af.Batch.submit(
    {
        "file_id": "file_abc123",
        "operation": "label",
        "categories": ["positive", "negative", "neutral"],
        "webhook_url": "https://your-app.com/webhooks/batch-complete",
    }
)

print(batch.id)      # "batch_xyz789"
print(batch.status)  # "queued"
```

### Monitoring progress

```python
# Refresh status from the server
await batch.refresh()

print(batch.status)    # "processing"
print(batch.progress)  # 0.45
```

### Retrieving output

```python
# Wait until complete, then get results
output = await batch.get_output()
print(output)
```

### Canceling a batch

```python
await batch.cancel()
```

## Properties

| Property | Type | Description |
|---|---|---|
| `id` | `str` | Batch UUID |
| `status` | `str` | `"queued"`, `"processing"`, `"completed"`, `"failed"`, or `"cancelled"` |
| `progress` | `float` | Completion percentage (0.0 to 1.0) |
| `created_at` | `datetime` | When the batch was submitted |
| `completed_at` | `datetime | None` | When the batch finished |
| `error` | `str | None` | Error message if the batch failed |