"""Built-in eval environment contributions."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

from framework.extensions.eval_environments import (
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
        eval_record_uuids,
        resolve_named_account_key,
    )

    arguments = dict(request.arguments)
    # Account ids the environment hands out, and keys mapped to UUIDs before validation, arrive as canonical UUIDs.
    # Interactions match on the keys, so every argument naming a record UUID is mapped back to that record's key.
    keys_by_uuid = {record_uuid: key for key, record_uuid in eval_record_uuids(request.initial_state).items()}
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
    from framework.evals.reference import CORE_EVAL_TIMEZONE

    return EvalEnvironmentReferenceGuidance(
        reference_datetime=_REFERENCE_DATETIME,
        timezone=CORE_EVAL_TIMEZONE,
        prompt_guidance=(
            "<eval_environment_mode>\n"
            "The reference time for this evaluation is 2026-07-15T12:00:00Z. "
            "Resolve relative dates from this moment in the user's timezone.\n"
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
                EvalEnvironmentDataset(id="core", scenario_file=dataset_root / "core.json"),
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
            reference_guidance=_core_reference_guidance,
        ),
    )


def register_builtin_eval_environments() -> None:
    for contribution in builtin_eval_environments():
        eval_environment_registry.register(contribution)


__all__ = ["builtin_eval_environments", "register_builtin_eval_environments"]
