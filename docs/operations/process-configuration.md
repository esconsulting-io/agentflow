# Process configuration ownership

Operational settings are read and validated once by `config/settings.py` before startup. Restart the process after changing deployment configuration. Consumers use the validated settings object; invalid values fail startup instead of selecting private fallbacks.

These defaults come from field metadata, not a running process. No credential values are included.

| Setting | Default | Constraints |
| --- | --- | --- |
| `WORKER_MODE` | `None` | `Optional[Literal['web', 'worker', 'both']]`;  |
| `UVICORN_WORKERS` | `None` | `int \| None`; Gt(gt=0) |
| `WEB_CONCURRENCY` | `None` | `int \| None`; Gt(gt=0) |
| `GUNICORN_WORKERS` | `None` | `int \| None`; Gt(gt=0) |
| `BATCH_WORKER_MAX_BACKGROUND_TASKS` | `20` | `<class 'int'>`; Gt(gt=0) |
| `BATCH_WORKER_MAX_BACKGROUND_TASKS_PER_TENANT` | `None` | `int \| None`; Gt(gt=0) |
| `BATCH_WORKER_POLL_INTERVAL_SECONDS` | `2.0` | `<class 'float'>`; Ge(ge=0.1), allow_inf_nan=False |
| `INTERIM_WAKE_CONCURRENCY` | `8` | `<class 'int'>`; Gt(gt=0) |
| `CONVERSATION_WAKE_BUDGET` | `60` | `<class 'int'>`; Gt(gt=0) |
| `AGENTFLOW_ENABLE_PUBLIC_DOCS` | `None` | `bool \| None`;  |
| `AGENTFLOW_MAX_REQUEST_BODY_BYTES` | `109051904` | `<class 'int'>`; Ge(ge=0) |
| `AGENTFLOW_CHAT_SERVICE_TIER` | `None` | `Optional[Literal['auto', 'default', 'flex', 'priority']]`;  |
| `AGENTFLOW_BACKGROUND_SERVICE_TIER` | `None` | `Optional[Literal['auto', 'default', 'flex', 'priority']]`;  |
| `ANTHROPIC_SYSTEM_PROMPT_CACHE_TTL` | `None` | `Optional[Literal['5m', '1h']]`;  |
| `ANTHROPIC_CONVERSATION_HISTORY_CACHE_TTL` | `None` | `Optional[Literal['5m', '1h']]`;  |
| `ANTHROPIC_PRIOR_TURN_CACHE` | `True` | `<class 'bool'>`;  |
| `ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS` | `4` | `<class 'int'>`; Gt(gt=0) |
| `OPENAI_PROMPT_CACHE_RETENTION` | `'24h'` | `Literal['in_memory', '24h']`;  |
| `AGENTFLOW_PYODIDE_DIR` | `None` | `str \| None`;  |
| `AGENTFLOW_DENO_PATH` | `None` | `str \| None`;  |
| `AGENTFLOW_SANDBOX_RUNNER_ENTRY` | `None` | `str \| None`;  |
| `AGENTFLOW_BILLING_RECONCILIATION_SCOPES_FILE` | `None` | `str \| None`; MinLen(min_length=1) |
| `BUCKET_PREFIX` | `None` | `str \| None`;  |
| `S3_ALLOW_UNHARDENED_LOCAL_ENDPOINT` | `False` | `<class 'bool'>`;  |
| `S3_UNHARDENED_LOCAL_ENDPOINT_HOSTS` | `''` | `<class 'str'>`;  |

`WORKER_MODE` omission permits `both` locally; non-local startup requires an explicit role. HTTP worker hints use the first configured UVICORN / WEB_CONCURRENCY / GUNICORN value, otherwise one. The per-tenant background limit inherits the process background limit when omitted. Docs default to local-only. A request-body limit of zero disables the limit.

Omitted service tiers defer to tenant/default policy. Omitted cache TTLs use the existing model/breakpoint default (5m where supported). Validity against a selected model, including mixed TTL ordering and retention support, remains checked before provider dispatch. Empty prior-turn enablement/threshold preserves the documented defaults.

Optional sandbox paths retain packaged asset/PATH resolution when omitted; the sandbox verifies assets and executable availability when used. Optional reconciliation scope files are validated by the reconciliation owner before use. S3 local hardening bypass remains off by default and requires the explicit local environment/hostname allowlist.

Other process settings remain validated in the same configuration module or their canonical database endpoint/pool boundary. Module-level bootstrap exports remain supported; this is not a second configuration registry. See `.env.sample` for deployment examples.

Direct environment reads remain at boundaries that require their semantics: rotating provider/admin credentials, AWS SDK credentials/endpoint identity, tenant-discovery selectors, sanitized subprocess environments and SDK instrumentation. Tenant policy and request-bound credentials remain separate from cached process configuration.
