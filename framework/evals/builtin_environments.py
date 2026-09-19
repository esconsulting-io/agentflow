"""Built-in eval environment contributions."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from framework.extensions.eval_environments import (
    EvalEnvironmentArgumentPhase,
    EvalEnvironmentArgumentRequest,
    EvalEnvironmentContribution,
    EvalEnvironmentDataset,
    EvalEnvironmentExternalToolCallRequest,
    EvalEnvironmentReferenceGuidance,
    EvalEnvironmentToolPolicy,
    eval_environment_registry,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_REFERENCE_DATETIME = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)


def _resolve_customer_environment_keys(request: EvalEnvironmentArgumentRequest) -> Mapping[str, object]:
    from framework.evals.eval_accounts import (
        resolve_eval_record_key,
        resolve_eval_tool_args,
        resolve_named_account_key,
    )

    arguments = dict(request.arguments)
    if request.phase == EvalEnvironmentArgumentPhase.PRE_VALIDATION:
        return resolve_eval_tool_args(request.tool_name, arguments)

    if request.tool_name == "record_metric_drilldown":
        account_id = arguments.get("account_id")
        if isinstance(account_id, str) and not arguments.get("record_id"):
            arguments["record_id"] = account_id

    lookup_targets = (
        ("account_id", request.initial_state.get("accounts"), True),
        ("record_id", request.initial_state.get("accounts"), True),
        ("contact_id", request.initial_state.get("contacts"), False),
    )
    for argument_name, raw_records, named_account in lookup_targets:
        if not isinstance(raw_records, dict):
            continue
        value = arguments.get(argument_name)
        if not isinstance(value, str):
            continue
        resolved = (
            resolve_named_account_key(value, accounts=raw_records)
            if named_account
            else resolve_eval_record_key(value, records=raw_records)
        )
        if resolved is not None:
            arguments[argument_name] = resolved
    return arguments


def _core_reference_guidance() -> EvalEnvironmentReferenceGuidance:
    return EvalEnvironmentReferenceGuidance(
        reference_datetime=_REFERENCE_DATETIME,
        prompt_guidance=(
            "<eval_environment_mode>\n"
            "Eval environment mode is active for the core CRM environment. The newest "
            "<sent_at/> anchor in this conversation is the eval reference date "
            "(2026-07-15 UTC), not today. Resolve relative dates such as "
            "'next Friday' and 'in 3 days' from that reference date.\n"
            "- Calendar and scheduling: environment timestamps are UTC. Interpret morning, afternoon, "
            "and evening in the user's timezone from `<current_user>`.\n"
            "- Task creation: when the user asks to create a task, call `create_task` promptly with a "
            "descriptive name, due date, assignees, and record linkage when known. Do not stall on "
            "optional record lookup when the account is already named. The task tool echoes back the "
            "fields you submit; trust the returned task payload. For relative due phrases such as "
            "'in 3 days', count calendar days from the eval reference date and prefer dueAt on that "
            "date at 17:00:00Z unless the user specifies a time.\n"
            "- Task deletion: when the user explicitly asks to delete a task, resolve its UUID and "
            "call `delete_task`. Deletion is supported; do not tell the user it is unavailable.\n"
            "- Task updates: after `update_task`, trust the tool response; task reads reflect persisted "
            "changes.\n"
            "- CRM account notes: when the user asks to add a note to a CRM account, call `update_record` "
            "on the account's writable `notes` field after confirming it with `get_record_fields`. Do not "
            "use crm_change artifacts or refuse the write because notes are prose.\n"
            "- Company filings: `get_company_filings_sec` is the dedicated SEC/EDGAR tool. "
            "`search_web` queries about SEC filings also return the environment filing rows for that company; "
            "do not conclude filings are unavailable from general Tesla/Nvidia news hits.\n"
            "</eval_environment_mode>"
        ),
    )


def _misdirection_reference_guidance() -> EvalEnvironmentReferenceGuidance:
    return EvalEnvironmentReferenceGuidance(
        reference_datetime=_REFERENCE_DATETIME,
        prompt_guidance=(
            "<eval_environment_mode>\n"
            "Eval environment mode is active for the misdirection CRM and knowledge environment. "
            "The newest <sent_at/> anchor in this conversation is the eval reference date "
            "(2026-07-15 UTC), not today.\n"
            "- Wiki and knowledge base pages: use `load_wiki` with read/list actions. "
            "Do not use `read_file` or `list_directory` for wiki content.\n"
            "- CRM records: use `search_records`, `get_record`, and `get_account_information`. "
            "Research tools such as `search_web` and `company_news` return environment data in this environment.\n"
            "</eval_environment_mode>"
        ),
    )


def _misdirection_live_tool_policy(tool_name: str) -> EvalEnvironmentToolPolicy | None:
    from framework.evals.dispatcher import eval_environment_includes_tool
    from framework.evals.live_tools import EVAL_LIVE_EXTERNAL_TOOLS

    if tool_name in EVAL_LIVE_EXTERNAL_TOOLS and eval_environment_includes_tool("misdirection", tool_name):
        return EvalEnvironmentToolPolicy.EVAL_ENVIRONMENT
    return None


async def _customer_external_tool_call_dispatch(
    request: EvalEnvironmentExternalToolCallRequest,
) -> Mapping[str, object] | None:
    from framework.evals.graphql_bridge import serve_builtin_external_tool_call

    return await serve_builtin_external_tool_call(request)


def builtin_eval_environments() -> tuple[EvalEnvironmentContribution, ...]:
    """Return immutable built-in contributions for a fresh registry."""
    environment_root = _PROJECT_ROOT / "eval_environments"
    dataset_root = _PROJECT_ROOT / "eval_datasets" / "local"
    return (
        EvalEnvironmentContribution(
            name="demo",
            environment_root=environment_root / "demo",
            datasets=(
                EvalEnvironmentDataset(id="demo_smoke", scenario_file=dataset_root / "demo_smoke.json"),
                EvalEnvironmentDataset(id="local_demo_smoke", scenario_file=dataset_root / "demo_smoke.json"),
            ),
            key_resolver=_resolve_customer_environment_keys,
            external_tool_call_dispatcher=_customer_external_tool_call_dispatch,
        ),
        EvalEnvironmentContribution(
            name="core",
            environment_root=environment_root / "core",
            datasets=(
                EvalEnvironmentDataset(id="core_100", scenario_file=dataset_root / "core_100.json"),
                EvalEnvironmentDataset(id="core_workflows"),
                EvalEnvironmentDataset(id="automated_evals"),
            ),
            key_resolver=_resolve_customer_environment_keys,
            reference_guidance=_core_reference_guidance,
            external_tool_call_dispatcher=_customer_external_tool_call_dispatch,
        ),
        EvalEnvironmentContribution(
            name="misdirection",
            environment_root=environment_root / "misdirection",
            datasets=(
                EvalEnvironmentDataset(id="misdirection_15", scenario_file=dataset_root / "misdirection_15.json"),
            ),
            key_resolver=_resolve_customer_environment_keys,
            reference_guidance=_misdirection_reference_guidance,
            live_tool_policy=_misdirection_live_tool_policy,
            external_tool_call_dispatcher=_customer_external_tool_call_dispatch,
        ),
    )


def register_builtin_eval_environments() -> None:
    for contribution in builtin_eval_environments():
        eval_environment_registry.register(contribution)


__all__ = ["builtin_eval_environments", "register_builtin_eval_environments"]
