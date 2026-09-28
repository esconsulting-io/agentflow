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
    EvalEnvironmentReferenceGuidance,
    eval_environment_registry,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_REFERENCE_DATETIME = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)


# Arguments that carry an environment record key and the initial-state collection that owns the key. A `record_id`
# belongs to the collection its call's `object_type` names; the tools whose `record_id` has no `object_type`
# (record_metric_drilldown, search_meetings) take an account.
_RECORD_KEY_COLLECTIONS = {"account_id": "accounts", "contact_id": "contacts"}
_RECORD_COLLECTIONS = ("accounts", "contacts", "opportunities")


def _record_key_collection(argument_name: str, arguments: Mapping[str, object]) -> object:
    if argument_name == "record_id":
        return arguments.get("object_type", "accounts")
    return _RECORD_KEY_COLLECTIONS.get(argument_name)


def _record_keys(collection: object, initial_state: Mapping[str, object]) -> Mapping[str, object]:
    records = initial_state.get(collection) if isinstance(collection, str) else None
    return records if isinstance(records, dict) else {}


def _environment_key(value: object, keys_by_uuid: Mapping[str, str]) -> object:
    if isinstance(value, str):
        return keys_by_uuid.get(value, value)
    if isinstance(value, list):
        return [_environment_key(item, keys_by_uuid) for item in value]
    return value


def _resolve_customer_environment_keys(request: EvalEnvironmentArgumentRequest) -> Mapping[str, object]:
    from framework.evals.eval_accounts import (
        eval_account_key_to_uuid,
        resolve_eval_record_uuid,
        resolve_named_account_key,
    )

    arguments = dict(request.arguments)
    if request.phase == EvalEnvironmentArgumentPhase.PRE_VALIDATION:
        for argument_name, value in request.arguments.items():
            records = _record_keys(_record_key_collection(argument_name, arguments), request.initial_state)
            if isinstance(value, str) and value in records and argument_name in request.argument_schemas:
                arguments[argument_name] = resolve_eval_record_uuid(
                    value, argument_schema=request.argument_schemas[argument_name]
                )
        return arguments

    # Account ids the environment hands out, and keys mapped to UUIDs before validation, arrive as canonical UUIDs.
    # Interactions match on the keys, so every argument naming a record UUID is mapped back to that record's key.
    keys_by_uuid = {
        eval_account_key_to_uuid(key): key
        for collection in _RECORD_COLLECTIONS
        for key in _record_keys(collection, request.initial_state)
    }
    arguments = {name: _environment_key(value, keys_by_uuid) for name, value in arguments.items()}

    if request.tool_name == "record_metric_drilldown":
        account_id = arguments.get("account_id")
        if isinstance(account_id, str) and not arguments.get("record_id"):
            arguments["record_id"] = account_id

    accounts = dict(_record_keys("accounts", request.initial_state))
    for argument_name in ("account_id", "record_id"):
        value = arguments.get(argument_name)
        if not isinstance(value, str) or _record_key_collection(argument_name, arguments) != "accounts":
            continue
        if (account_key := resolve_named_account_key(value, accounts=accounts)) is not None:
            arguments[argument_name] = account_key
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
            "- Company filings: SEC filings come from `get_company_filings_sec`; call it rather than rephrasing "
            "`search_web` queries, which return the same environment filing rows for that company. Do not conclude "
            "filings are unavailable from general Tesla/Nvidia news hits.\n"
            "- CRM schema: field lists and picklist values such as opportunity stages come from `get_record_fields` "
            "and `describe_picklist`, which RecordsAgent holds; delegate to RecordsAgent for them.\n"
            "- Errors: repeating a call with identical arguments after an error returns the same error. Change the "
            "arguments, use the tool the error names, or explain the failure.\n"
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


def builtin_eval_environments() -> tuple[EvalEnvironmentContribution, ...]:
    """Return immutable built-in contributions for a fresh registry."""
    environment_root = _PROJECT_ROOT / "eval_environments"
    dataset_root = _PROJECT_ROOT / "eval_datasets" / "local"
    return (
        EvalEnvironmentContribution(
            name="demo",
            environment_root=environment_root / "demo",
            datasets=(
                EvalEnvironmentDataset(
                    id="demo_smoke",
                    scenario_file=dataset_root / "demo_smoke.json",
                    question_set_name="Demo smoke test",
                ),
                EvalEnvironmentDataset(id="local_demo_smoke", scenario_file=dataset_root / "demo_smoke.json"),
            ),
            key_resolver=_resolve_customer_environment_keys,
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
        ),
        EvalEnvironmentContribution(
            name="misdirection",
            environment_root=environment_root / "misdirection",
            datasets=(
                EvalEnvironmentDataset(id="misdirection_15", scenario_file=dataset_root / "misdirection_15.json"),
            ),
            key_resolver=_resolve_customer_environment_keys,
            reference_guidance=_misdirection_reference_guidance,
        ),
    )


def register_builtin_eval_environments() -> None:
    for contribution in builtin_eval_environments():
        eval_environment_registry.register(contribution)


__all__ = ["builtin_eval_environments", "register_builtin_eval_environments"]
