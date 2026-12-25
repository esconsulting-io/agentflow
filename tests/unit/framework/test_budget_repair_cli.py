"""Operator input contracts fail before opening financial services."""

from datetime import date
import json

import pytest

from agentflow_core.budget.operator_repair import InventoryTarget, decode_cursor, encode_cursor
from agentflow_core.scripts import recover_funder_authority as cli


@pytest.mark.parametrize(
    "tenant,environment,period",
    [
        (" tenant", "test", date(2026, 10, 1)),
        ("tenant", "TEST", date(2026, 10, 1)),
        ("tenant", "test", date(2026, 10, 2)),
    ],
)
def test_exact_target_rejects_normalization(tenant, environment, period):
    with pytest.raises(ValueError):
        InventoryTarget(tenant, environment, period)


def test_cursor_is_bound_to_exact_target():
    target = InventoryTarget("tenant", "test", date(2026, 10, 1))
    cursor = encode_cursor(target, "a" * 64)
    assert decode_cursor(target, cursor) == "a" * 64
    with pytest.raises(ValueError):
        decode_cursor(InventoryTarget("other", "test", target.period), cursor)
    with pytest.raises(ValueError):
        decode_cursor(target, "not-json")


@pytest.mark.parametrize(
    "arguments",
    [
        ["inventory", "--tenant", "tenant"],
        ["inventory", "--tenant", "tenant", "--environment", "test", "--period", "2026-10-02"],
        ["repair", "--tenant", "tenant", "--environment", "test", "--period", "2026-10-01"],
    ],
)
def test_new_actions_require_exact_target(arguments):
    with pytest.raises(SystemExit) as error:
        cli.parse_args(arguments)
    assert error.value.code == 2


def test_inventory_does_not_require_operator_mutation_fields():
    args = cli.parse_args(["inventory", "--tenant", "tenant", "--environment", "test", "--period", "2026-10-01"])
    assert args.actor is None and args.reason is None


def test_context_file_rejects_hidden_normalization(tmp_path):
    from agentflow_core.budget.operator_repair import load_context_file

    path = tmp_path / "context.json"
    path.write_text(
        json.dumps(
            {
                "provider": " core ",
                "funderSubject": {
                    "provider": " core ",
                    "subjectType": "tenant",
                    "subjectId": "tenant",
                },
            }
        )
    )
    with pytest.raises(ValueError):
        load_context_file(path)


@pytest.mark.parametrize(
    "kind,expected,code", [("pending", "checkpointed_closed", 2), ("refusal", "refused", 3), ("failure", "failed", 4)]
)
def test_cli_structured_exit_contract_redacts_failures(monkeypatch, capsys, kind, expected, code):
    import uuid

    from agentflow_core.budget.funder_rebuild import RebuildPending
    from agentflow_core.budget.operator_repair import RepairRefused

    args = cli.parse_args(
        [
            "repair",
            "--tenant",
            "tenant",
            "--environment",
            "test",
            "--period",
            "2026-10-01",
            "--subject",
            "a" * 64,
            "--actor",
            "operator",
            "--reason",
            "qa",
        ]
    )
    error = (
        RebuildPending(uuid.uuid4())
        if kind == "pending"
        else (RepairRefused("context_mismatch") if kind == "refusal" else RuntimeError("password=do-not-print"))
    )
    monkeypatch.setattr(cli, "parse_args", lambda: args)

    def fail(coroutine):
        coroutine.close()
        raise error

    monkeypatch.setattr(cli.asyncio, "run", fail)
    with pytest.raises(SystemExit) as exit_error:
        cli.main()
    assert exit_error.value.code == code
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["status"] == expected and payload["target"]["subject"] == "a" * 64
    assert "password" not in output and "do-not-print" not in output
    if kind == "pending":
        assert payload["resume_run_id"]


@pytest.mark.parametrize(
    "extra",
    [
        ["--cap", "0"],
        ["--policy-digest", "a" * 64],
        ["--limit", "101"],
        ["--cursor", "invalid"],
        ["--actor", "actor"],
        ["--context-file", "x.json"],
    ],
)
def test_inventory_rejects_mutation_options_and_invalid_bounds(extra):
    with pytest.raises(SystemExit):
        cli.parse_args(["inventory", "--tenant", "tenant", "--environment", "test", "--period", "2026-10-01", *extra])


def test_context_file_rejects_duplicate_identity_fields(tmp_path):
    from agentflow_core.budget.operator_repair import load_context_file

    path = tmp_path / "duplicate.json"
    path.write_text(
        '{"provider":"core","provider":"other","funderSubject":'
        '{"provider":"other","subjectType":"tenant","subjectId":"tenant"}}'
    )
    with pytest.raises(ValueError, match="duplicate"):
        load_context_file(path)


async def test_wrong_environment_refuses_before_extension_or_database_work(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from agentflow_core.budget.operator_repair import RepairRefused
    from agentflow_core.config import settings as config

    monkeypatch.setattr(config.settings, "ENVIRONMENT", "actual")
    database = AsyncMock(side_effect=AssertionError("must not open database"))
    extensions = MagicMock(side_effect=AssertionError("must not load extensions"))
    monkeypatch.setattr(cli, "get_database", database)
    monkeypatch.setattr("agentflow_core.extensions.loader.load_configured_extensions", extensions)
    args = cli.parse_args(["inventory", "--tenant", "tenant", "--environment", "other", "--period", "2026-10-01"])
    with pytest.raises(RepairRefused, match="target_binding_mismatch"):
        await cli.run(args)
    database.assert_not_awaited()
    extensions.assert_not_called()


@pytest.mark.parametrize("action", ["initialize", "cutover", "blockers", "hold-exposure", "exclude-exposure"])
def test_retired_accounting_actions_are_rejected_before_services_open(action):
    with pytest.raises(SystemExit) as error:
        cli.parse_args([action, "--tenant", "tenant"])
    assert error.value.code == 2


@pytest.mark.parametrize("option", ["--confirm-legacy-writers-quiesced", "--allow-live-legacy-writers"])
def test_repair_rejects_retired_writer_overrides(option):
    with pytest.raises(SystemExit) as error:
        cli.parse_args(
            [
                "repair",
                "--tenant",
                "tenant",
                "--environment",
                "test",
                "--period",
                "2026-10-01",
                "--subject",
                "a" * 64,
                "--actor",
                "operator",
                "--reason",
                "incident",
                option,
            ]
        )
    assert error.value.code == 2
