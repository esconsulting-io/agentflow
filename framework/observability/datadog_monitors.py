"""Portable Datadog monitor definitions for AgentFlow."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import re
from typing import Literal

ALERT_ROUTE_ENV_VAR = "DATADOG_AGENTFLOW_BACKGROUND_ALERT_ROUTE"
GUARDRAIL_ROUTE_ENV_VAR = "DATADOG_AGENTFLOW_GUARDRAIL_ALERT_ROUTE"
ALERT_ROUTE_TOKEN = "@@DATADOG_AGENTFLOW_BACKGROUND_ALERT_ROUTE@@"
MANAGED_TAG = "managed_by:agentflow-core"
RUNBOOK_URL = (
    "https://github.com/esconsulting-io/agentflow-internal/blob/main/core/docs/runbooks/background-maintenance.md"
)


@dataclass(frozen=True, slots=True)
class MonitorTarget:
    """Identity supplied by the deployment that installs the monitors."""

    deployment: str
    environment: str
    service: str


@dataclass(frozen=True, slots=True)
class MonitorOptions:
    thresholds: dict[str, int]
    evaluation_delay: int = 120
    include_tags: bool = True
    notify_audit: bool = False
    notify_no_data: bool = False
    renotify_interval: int = 0
    require_full_window: bool = False
    new_group_delay: int | None = None


@dataclass(frozen=True, slots=True)
class MonitorDefinition:
    managed_id: str
    name: str
    type: Literal["metric alert", "log alert"]
    query: str
    message: str
    tags: tuple[str, ...]
    priority: Literal[1, 2, 3]
    options: MonitorOptions

    def datadog_payload(self) -> dict[str, object]:
        options = asdict(self.options)
        if options["new_group_delay"] is None:
            del options["new_group_delay"]
        return {
            "name": self.name,
            "type": self.type,
            "query": self.query,
            "message": self.message,
            "tags": [*self.tags, f"monitor_id:{self.managed_id}"],
            "priority": self.priority,
            "options": options,
        }


def _require_component(name: str, value: str) -> str:
    stripped = _require_nonempty(name, value)
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", stripped) is None:
        raise ValueError(f"{name} must contain only letters, numbers, dots, underscores, and hyphens")
    return stripped


def _require_nonempty(name: str, value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{name} must not be empty")
    return stripped


def validate_target(target: MonitorTarget) -> MonitorTarget:
    return MonitorTarget(
        deployment=_require_component("deployment", target.deployment),
        environment=_require_component("environment", target.environment),
        service=_require_component("service", target.service),
    )


def _target_key(target: MonitorTarget) -> str:
    raw = f"{target.deployment}-{target.environment}-{target.service}".lower()
    readable = re.sub(r"[^a-z0-9-]+", "-", raw).strip("-")
    digest = sha256(raw.encode()).hexdigest()[:12]
    return f"{readable}-{digest}"


def _scope(target: MonitorTarget) -> str:
    return f"deployment:{target.deployment},env:{target.environment},service:{target.service}"


def _tags(target: MonitorTarget, priority: Literal[1, 2, 3], *, family: str, source: str) -> tuple[str, ...]:
    return (
        "team:platform",
        "owner:platform",
        f"service:agentflow-{family}",
        MANAGED_TAG,
        f"source:{source}",
        f"deployment:{target.deployment}",
        f"env:{target.environment}",
        f"target_service:{target.service}",
        f"priority:p{priority}",
    )


def _options(critical: int, warning: int | None = None, *, grouped: bool = False) -> MonitorOptions:
    thresholds = {"critical": critical}
    if warning is not None:
        thresholds["warning"] = warning
    return MonitorOptions(thresholds=thresholds, new_group_delay=300 if grouped else None)


def _message(alert: str, warning: str, recovery: str) -> str:
    return (
        f"{{{{#is_alert}}}}{alert} Follow the runbook before changing worker switches or budgets."
        f"{{{{/is_alert}}}}{{{{#is_warning}}}}{warning} Inspect the outcome split before it reaches the paging "
        f"threshold.{{{{/is_warning}}}}{{{{#is_recovery}}}}{recovery} Confirm the underlying outcome rate stayed "
        f"healthy before closing.{{{{/is_recovery}}}}\n\nRoute: {ALERT_ROUTE_TOKEN}\nRunbook: {RUNBOOK_URL}"
    )


def _definition(
    target: MonitorTarget,
    *,
    identifier: str,
    name: str,
    monitor_type: Literal["metric alert", "log alert"],
    query: str,
    message: str,
    priority: Literal[1, 2, 3],
    options: MonitorOptions,
    family: str = "background",
    source: str = "background-maintenance",
) -> MonitorDefinition:
    return MonitorDefinition(
        managed_id=f"{identifier}-{_target_key(target)}",
        name=name,
        type=monitor_type,
        query=query,
        message=message,
        tags=_tags(target, priority, family=family, source=source),
        priority=priority,
        options=options,
    )


def background_maintenance_monitors(target: MonitorTarget, *, alert_route: str) -> tuple[MonitorDefinition, ...]:
    """Render the complete, deployment-scoped background-maintenance monitor family."""

    target = validate_target(target)
    route = _require_nonempty(ALERT_ROUTE_ENV_VAR, alert_route)
    scope = _scope(target)
    label = f"{target.deployment}/{target.environment}/{target.service}"

    definitions = (
        _definition(
            target,
            identifier="agentflow-background-worker-error-storm",
            name=f"[P1] [{label}] AgentFlow background workers have an error storm",
            monitor_type="log alert",
            # Application-submitted JSON logs carry service and env, but deployment is
            # infrastructure metadata and is not reliably attached to each log event.
            query=(
                f'logs("service:{target.service} env:{target.environment} status:error")'
                '.index("*")'
                '.rollup("count").last("10m") >= 100'
            ),
            message=_message(
                "AgentFlow background workers produced at least 100 error logs in 10 minutes across this deployment. "
                "Group errors by message, tenant, and job type, then fix or contain the repeating source.",
                "AgentFlow background workers produced at least 50 error logs in 10 minutes across this deployment.",
                "The deployment-wide background-worker error volume returned below the threshold.",
            ),
            priority=1,
            options=_options(100, 50),
        ),
        _definition(
            target,
            identifier="agentflow-memory-maintenance-error-rate",
            name=f"[P2] [{label}] AgentFlow memory maintenance is error-looping",
            monitor_type="metric alert",
            query=(
                f"sum(last_10m):sum:agentflow.sleep_time_memory{{{scope},outcome:error}} by {{tenant}}.as_count() >= 20"
            ),
            message=_message(
                "AgentFlow memory maintenance recorded at least 20 failed attempts in 10 minutes for {{tenant.name}}. "
                "Check the exception pattern and whether retries are still spending.",
                "AgentFlow memory maintenance recorded at least 5 failed attempts in 10 minutes for {{tenant.name}}.",
                "The memory-maintenance error rate returned below the threshold for {{tenant.name}}.",
            ),
            priority=2,
            options=_options(20, 5, grouped=True),
        ),
        _definition(
            target,
            identifier="agentflow-wiki-maintenance-error-rate",
            name=f"[P2] [{label}] AgentFlow wiki maintenance is error-looping",
            monitor_type="metric alert",
            query=(
                f"sum(last_10m):sum:agentflow.sleep_time_wiki_curation{{{scope},outcome:wiki_error}} "
                "by {tenant}.as_count() >= 20"
            ),
            message=_message(
                "AgentFlow wiki maintenance recorded at least 20 failed attempts in 10 minutes for {{tenant.name}}. "
                "Check the exception pattern before changing retry or budget settings.",
                "AgentFlow wiki maintenance recorded at least 5 failed attempts in 10 minutes for {{tenant.name}}.",
                "The wiki-maintenance error rate returned below the threshold for {{tenant.name}}.",
            ),
            priority=2,
            options=_options(20, 5, grouped=True),
        ),
        _definition(
            target,
            identifier="agentflow-maintenance-budget-exhausted",
            name=f"[P2] [{label}] AgentFlow maintenance budget exhausted",
            monitor_type="metric alert",
            query=(
                f"sum(last_15m):sum:agentflow.maintenance_budget.exhausted{{{scope}}} by {{tenant}}.as_count() >= 1"
            ),
            message=_message(
                "AgentFlow refused maintenance because {{tenant.name}} reached its monthly maintenance cap. User "
                "chat remains available; memory and wiki maintenance are deferred. Verify Maintenance usage before "
                "raising the cap.",
                "AgentFlow is approaching the maintenance budget-refusal threshold for {{tenant.name}}.",
                "No further budget refusals were observed for {{tenant.name}}.",
            ),
            priority=2,
            options=_options(1, grouped=True),
        ),
        _definition(
            target,
            identifier="agentflow-maintenance-claims-stuck",
            name=f"[P3] [{label}] AgentFlow maintenance claims need reconciliation",
            monitor_type="metric alert",
            query=(f"max(last_30m):max:agentflow.sleep_time_maintenance.stuck_claims{{{scope}}} by {{tenant}} > 0"),
            message=_message(
                "AgentFlow reports repeatedly unresolved maintenance claims for {{tenant.name}}. This does not "
                "authorize replay: inspect dispatch evidence and the reconciliation runbook first.",
                "AgentFlow reports unresolved maintenance claims for {{tenant.name}}.",
                "No stuck maintenance claims are currently reported for {{tenant.name}}.",
            ),
            priority=3,
            options=_options(0, grouped=True),
        ),
    )
    return tuple(
        MonitorDefinition(
            managed_id=item.managed_id,
            name=item.name,
            type=item.type,
            query=item.query,
            message=item.message.replace(ALERT_ROUTE_TOKEN, route),
            tags=item.tags,
            priority=item.priority,
            options=item.options,
        )
        for item in definitions
    )


def guardrail_monitors(target: MonitorTarget, *, alert_route: str) -> tuple[MonitorDefinition, ...]:
    """Count unevaluated prompt and response checks independently for each tenant and outcome."""
    target = validate_target(target)
    route = _require_nonempty(GUARDRAIL_ROUTE_ENV_VAR, alert_route)
    return (
        _definition(
            target,
            family="guardrails",
            source="guardrail-evaluation",
            identifier="agentflow-guardrail-evaluation-failures",
            name=f"[P2] [{target.deployment}/{target.environment}/{target.service}] Guardrail evaluations failed",
            monitor_type="metric alert",
            query=(
                f"sum(last_10m):sum:agentflow.guardrails.evaluation_failed{{{_scope(target)}}} "
                "by {tenant,stage,outcome}.as_count() >= 5"
            ),
            message=(
                "AgentFlow could not evaluate the {{stage.name}} guardrail for {{tenant.name}}. "
                "The outcome {{outcome.name}} identifies whether the affected turn continued or was blocked. "
                "Inspect the conversation review, provider availability and budget admission. "
                "https://github.com/esconsulting-io/agentflow-internal/blob/main/core/docs/operations/"
                "guardrail-provider-deadlines.md "
                f"{route}"
            ),
            priority=2,
            options=MonitorOptions(thresholds={"critical": 5, "warning": 1}, new_group_delay=0),
        ),
    )
