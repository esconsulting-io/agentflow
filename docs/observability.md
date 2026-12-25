# Observability backends

Rulebook OBS-3, roadmap C29. Core emits metrics, trace spans, log trace-correlation and LLM-call spans through
`agentflow_core/observability`, which hands them to one backend. No other Core module imports a vendor package. Datadog is
the bundled backend and is an optional install.

## Installing

| Install | What you get |
|---|---|
| `pip install agentflow-backend` / `uv sync --no-default-groups` | Core with telemetry as no-ops. |
| `pip install 'agentflow-backend[datadog]'` | The Datadog backend (`ddtrace`, `datadog`). The Docker image installs it. |
| `uv sync` (development) | Everything, including Datadog, through the `dev` group. |

CI job `install without extras` installs only the core dependencies. It checks that neither vendor package is present,
imports `agentflow_core.app.asgi`, and gets a 200 from `/health`. The first-party Brand module needs the separate `[brand]` extra, so
the job sets `AGENTFLOW_FIRST_PARTY_MODULES=agentflow_core.first_party.model_council`; a slim deployment does the same.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `AGENTFLOW_OBSERVABILITY_BACKEND` | `datadog` | `datadog`, `none`, or the name of a backend an extension registered. |
| `AGENTFLOW_METRICS_ENABLED` | on | `false` turns metrics off. |
| `AGENTFLOW_TRACING_ENABLED` | on | `false` turns trace spans off. |
| `AGENTFLOW_LOG_TRACE_CORRELATION_ENABLED` | on | `false` stops stamping trace and span ids onto JSON log records. |
| `AGENTFLOW_LLM_TRACING_ENABLED` | on | `false` turns LLM-call spans off. |

A signal is emitted only when its switch is on and the backend provides it. Datadog keeps its own switches on top:
metrics (DogStatsD) and traces need `DD_TRACE_ENABLED=true`, and LLM spans need a truthy `DD_LLMOBS_ENABLED`. So an
existing Datadog deployment behaves exactly as before. With neither set, Core does not import `ddtrace`, which costs
about 0.7 s of CPU per process; log records still name the spans of a `ddtrace` that `ddtrace-run` loaded. When Datadog
is requested but the extra is missing, startup logs `observability.backend_unavailable` once and every signal is a
no-op.

## Interfaces

`agentflow_core/observability/backend.py` defines the typed surface:

- `MetricsSink`: `increment`, `histogram` and `gauge`, with `key:value` tag strings.
- `Tracer` and `Span`: `trace(name, service=, resource=, span_type=)`, `current_span()`, and
  `set_tag` / `set_tags` / `set_metric` / `finish`.
- Log correlation: a callable that returns the fields to add to each log record.
- LLM observability: the vendor's LLM-span API, which `agentflow_core/observability/llmobs.py` adapts.

An `ObservabilityBackend` bundles whichever of these a vendor supports; a missing field means that signal is off.
`register_observability_backend(name, factory)` adds a backend, and `use_observability_backend(...)` installs one for
a test. The lifespan calls `start_observability()` once, which starts exporters such as Datadog LLM Observability.

Call sites keep using `safe_increment` / `safe_histogram` / `safe_gauge` / `MetricsClient`, `start_span` /
`tag_span`, and the `llmobs` helpers. Nothing outside `agentflow_core/observability` changes when the backend does.

## Bounded tag values

The metrics facade allows each metric at most 500 distinct values per tag key, and tracks at most 10,000 (metric,
tag key) pairs. A new value beyond the cap is sent as `key:_other`, and `telemetry.metric_tag_overflow` is logged once
for that pair. A request id or user id that slips into a tag therefore cannot raise the backend's cardinality without
bound. Tenant tags count like any other tag.

## Gates

- `tests/unit/framework/observability/test_observability_backend.py::test_only_the_datadog_backend_imports_vendor_packages`
  fails any Core module, other than `agentflow_core/observability/datadog_backend.py`, that imports `ddtrace` or `datadog`.
- `tests/unit/test_required_dependency_contracts.py` keeps both packages in the `[datadog]` extra and out of the
  core dependencies.
- The `install without extras` CI job, described above.
