from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scripts import import_provider_rate_card as command


def _document(*, billing_scope_id: str | None = None) -> dict[str, object]:
    document: dict[str, object] = {
        "rate_card_id": "openai-public-2026-08-22",
        "provider": "openai",
        "source": "provider-published",
        "source_version": "2026-08-22",
        "effective_from": "2026-08-22T12:34:56+00:00",
        "effective_until": None,
        "currency": "USD",
        "entries": [
            {
                "model": "openai/gpt-5",
                "operation": "chat_completion",
                "meter": "input_tokens",
                "unit": "token",
                "unit_size": "1000000",
                "unit_price": "1.250000000000000000123456789",
                "dimensions": {"service_tier": "standard"},
            },
            {
                "model": "openai/gpt-5",
                "operation": "chat_completion",
                "meter": "output_tokens",
                "unit": "token",
                "unit_size": "1000000",
                "unit_price": "10",
                "dimensions": {},
            },
        ],
    }
    if billing_scope_id is not None:
        document["billing_scope_id"] = billing_scope_id
    return document


def test_json_numbers_and_decimal_strings_preserve_exact_precision(tmp_path: Path) -> None:
    path = tmp_path / "rate-card.json"
    path.write_text(
        """
        {
          "rate_card_id": "openai-public-2026-08-22",
          "provider": "openai",
          "source": "provider-published",
          "source_version": "2026-08-22",
          "effective_from": "2026-08-22T12:34:56Z",
          "effective_until": null,
          "currency": "USD",
          "entries": [{
            "model": "openai/gpt-5",
            "operation": "chat_completion",
            "meter": "input_tokens",
            "unit": "token",
            "unit_size": 1000000,
            "unit_price": 1.250000000000000000123456789,
            "dimensions": {}
          }]
        }
        """,
        encoding="utf-8",
    )

    card = command.load_rate_card(path)

    assert type(card.entries[0].unit_size) is Decimal
    assert card.entries[0].unit_size == Decimal("1000000")
    assert type(card.entries[0].unit_price) is Decimal
    assert card.entries[0].unit_price == Decimal("1.250000000000000000123456789")


def test_validation_only_is_the_default_and_never_calls_the_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "rate-card.json"
    path.write_text(json.dumps(_document()), encoding="utf-8")
    insert = AsyncMock()
    close = AsyncMock()
    monkeypatch.setattr(command, "insert_provider_rate_card", insert)
    monkeypatch.setattr(command, "close_control_database", close)

    assert command.main([str(path)]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "billing_scope_id": None,
        "digest": command.load_rate_card(path).digest,
        "entries": 2,
        "provider": "openai",
        "rate_card_id": "openai-public-2026-08-22",
        "status": "validated",
    }
    insert.assert_not_awaited()
    close.assert_not_awaited()


def test_apply_inserts_exactly_one_rate_card_and_closes_the_control_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "rate-card.json"
    path.write_text(json.dumps(_document(billing_scope_id="byo:tenant-a:openai")), encoding="utf-8")
    insert = AsyncMock()
    close = AsyncMock()
    monkeypatch.setattr(command, "insert_provider_rate_card", insert)
    monkeypatch.setattr(command, "close_control_database", close)

    assert command.main([str(path), "--apply"]) == 0

    imported = insert.await_args.args[0]
    assert imported.billing_scope_id == "byo:tenant-a:openai"
    prices = {entry.meter: entry.unit_price for entry in imported.entries}
    assert prices["input_tokens"] == Decimal("1.250000000000000000123456789")
    insert.assert_awaited_once()
    close.assert_awaited_once_with()
    assert json.loads(capsys.readouterr().out)["status"] == "applied"


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda document: document.pop("entries"), "missing required field"),
        (lambda document: document.update(entries=[]), "at least one entry"),
        (lambda document: document.update(currency="EUR"), "exactly USD"),
        (lambda document: document.update(effective_until="2026-09-01T00:00:00Z"), "must be null"),
        (lambda document: document.update(effective_from="2026-08-22T12:34:56"), "timezone-aware"),
        (
            lambda document: document["entries"][0].update(model="gpt-5"),  # type: ignore[index,union-attr]
            "openai.*qualified model ids",
        ),
    ],
)
def test_invalid_or_missing_documents_fail_before_store(
    mutation: Callable[[dict[str, object]], object],
    message: str,
) -> None:
    document = _document()
    mutation(document)

    with pytest.raises(command.RateCardImportError, match=message):
        command.rate_card_from_document(document)


def test_python_binary_float_is_rejected_instead_of_being_rounded() -> None:
    document = _document()
    entries = document["entries"]
    assert isinstance(entries, list)
    assert isinstance(entries[0], dict)
    entries[0]["unit_price"] = 1.25

    with pytest.raises(command.RateCardImportError, match="binary float"):
        command.rate_card_from_document(document)


def test_duplicate_json_keys_are_rejected_as_ambiguous(tmp_path: Path) -> None:
    path = tmp_path / "ambiguous.json"
    path.write_text(
        """
        {
          "rate_card_id": "first",
          "rate_card_id": "second",
          "provider": "openai",
          "source": "provider-published",
          "source_version": "2026-08-22",
          "effective_from": "2026-08-22T12:34:56Z",
          "effective_until": null,
          "currency": "USD",
          "entries": [{}]
        }
        """,
        encoding="utf-8",
    )

    with pytest.raises(command.RateCardImportError, match="duplicate JSON field 'rate_card_id'"):
        command.load_rate_card(path)


def test_malformed_json_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "malformed.json"
    path.write_text('{"rate_card_id":', encoding="utf-8")

    with pytest.raises(command.RateCardImportError, match="not valid JSON"):
        command.load_rate_card(path)


def test_duplicate_semantic_entries_are_rejected() -> None:
    document = _document()
    entries = document["entries"]
    assert isinstance(entries, list)
    entries.append(dict(entries[0]))

    with pytest.raises(command.RateCardImportError, match="duplicate semantic entries"):
        command.rate_card_from_document(document)


@pytest.mark.parametrize(
    ("billing_scope_id", "expected"),
    [(None, None), ("byo:tenant-a:openai", "byo:tenant-a:openai")],
)
def test_global_and_scoped_rate_card_identity_is_explicit(
    billing_scope_id: str | None,
    expected: str | None,
) -> None:
    card = command.rate_card_from_document(_document(billing_scope_id=billing_scope_id))

    assert card.billing_scope_id == expected


def test_explicit_null_billing_scope_is_provider_global() -> None:
    document = _document()
    document["billing_scope_id"] = None

    assert command.rate_card_from_document(document).billing_scope_id is None


def test_unexpected_apply_failure_does_not_print_database_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "rate-card.json"
    path.write_text(json.dumps(_document()), encoding="utf-8")
    secret = "postgresql://operator:super-secret@database/control"
    monkeypatch.setattr(command, "insert_provider_rate_card", AsyncMock(side_effect=RuntimeError(secret)))
    monkeypatch.setattr(command, "close_control_database", AsyncMock())

    assert command.main([str(path), "--apply"]) == 1

    captured = capsys.readouterr()
    assert secret not in captured.err
    assert json.loads(captured.err) == {"error": "provider rate card import failed", "status": "failed"}
