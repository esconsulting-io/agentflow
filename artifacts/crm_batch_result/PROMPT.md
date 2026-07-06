**CRM Batch Result:** render cached batch write results.

Use only as a ref tag after a batch record write tool returns a `cache_id`.

```xml
<crm_batch_result ref="CACHE_ID" />
```

Do not hand-author rows inside this tag. The cached payload contains:
`{operation, object_type, summary: {requested, succeeded, failed}, results: [{index, ok, id, error, name?}]}`.
