#!/usr/bin/env python3
"""Validate or explicitly import one immutable provider rate card."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sys
from typing import Any

from framework.billing.provider_rate_cards import (
    ProviderRateCard,
    ProviderRateEntry,
    insert_provider_rate_card,
)
from framework.control_database import close_control_database


class RateCardImportError(RuntimeError):
    """A rate-card document cannot be imported without guessing."""


_RATE_CARD_FIELDS = {
    "rate_card_id",
    "billing_scope_id",
    "provider",
    "source",
    "source_version",
    "effective_from",
    "effective_until",
    "currency",
    "entries",
}
_REQUIRED_RATE_CARD_FIELDS = _RATE_CARD_FIELDS - {"billing_scope_id"}
_ENTRY_FIELDS = {
    "model",
    "operation",
    "meter",
    "unit",
    "unit_size",
    "unit_price",
    "dimensions",
}


def _reject_json_constant(value: str) -> None:
    raise RateCardImportError(f"JSON numeric constant {value!r} is not allowed")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise RateCardImportError(f"duplicate JSON field {key!r} is ambiguous")
        value[key] = item
    return value


def _exact_string(value: object, *, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise RateCardImportError(f"{field_name} must be a non-empty, unpadded string")
    return value


def _exact_decimal(value: object, *, field_name: str, positive: bool = False) -> Decimal:
    if isinstance(value, float):
        raise RateCardImportError(f"{field_name} must not be a binary float; use a JSON number or decimal string")
    if isinstance(value, Decimal):
        parsed = value
    elif type(value) is str and value and value == value.strip():
        try:
            parsed = Decimal(value)
        except InvalidOperation as exc:
            raise RateCardImportError(f"{field_name} must be an exact decimal") from exc
    else:
        raise RateCardImportError(f"{field_name} must be a JSON number or decimal string")
    if not parsed.is_finite():
        raise RateCardImportError(f"{field_name} must be finite")
    if positive and parsed <= 0:
        raise RateCardImportError(f"{field_name} must be greater than zero")
    if not positive and parsed < 0:
        raise RateCardImportError(f"{field_name} cannot be negative")
    return parsed


def _timezone_aware_datetime(value: object, *, field_name: str) -> datetime:
    rendered = _exact_string(value, field_name=field_name)
    try:
        parsed = datetime.fromisoformat(rendered[:-1] + "+00:00" if rendered.endswith("Z") else rendered)
    except ValueError as exc:
        raise RateCardImportError(f"{field_name} must be an ISO 8601 datetime") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise RateCardImportError(f"{field_name} must be timezone-aware")
    return parsed


def _require_fields(
    value: Mapping[str, object],
    *,
    required: set[str],
    allowed: set[str],
    field_name: str,
) -> None:
    missing = sorted(required - value.keys())
    if missing:
        raise RateCardImportError(f"{field_name} is missing required field(s): {', '.join(missing)}")
    unexpected = sorted(value.keys() - allowed)
    if unexpected:
        raise RateCardImportError(f"{field_name} has unexpected field(s): {', '.join(unexpected)}")


def _dimensions(value: object, *, field_name: str) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise RateCardImportError(f"{field_name} must be an object of exact string values")
    dimensions: dict[str, str] = {}
    for key, item in value.items():
        exact_key = _exact_string(key, field_name=f"{field_name} key")
        dimensions[exact_key] = _exact_string(item, field_name=f"{field_name}[{exact_key!r}]")
    return dimensions


def _rate_entry(value: object, *, index: int) -> ProviderRateEntry:
    field_name = f"entries[{index}]"
    if not isinstance(value, Mapping):
        raise RateCardImportError(f"{field_name} must be an object")
    _require_fields(value, required=_ENTRY_FIELDS, allowed=_ENTRY_FIELDS, field_name=field_name)
    try:
        return ProviderRateEntry(
            model=_exact_string(value["model"], field_name=f"{field_name}.model"),
            operation=_exact_string(value["operation"], field_name=f"{field_name}.operation"),
            meter=_exact_string(value["meter"], field_name=f"{field_name}.meter"),
            unit=_exact_string(value["unit"], field_name=f"{field_name}.unit"),
            unit_size=_exact_decimal(value["unit_size"], field_name=f"{field_name}.unit_size", positive=True),
            unit_price=_exact_decimal(value["unit_price"], field_name=f"{field_name}.unit_price"),
            dimensions=_dimensions(value["dimensions"], field_name=f"{field_name}.dimensions"),
        )
    except (TypeError, ValueError) as exc:
        raise RateCardImportError(str(exc)) from exc


def rate_card_from_document(value: object) -> ProviderRateCard:
    if not isinstance(value, Mapping):
        raise RateCardImportError("rate card document must be a JSON object")
    _require_fields(
        value,
        required=_REQUIRED_RATE_CARD_FIELDS,
        allowed=_RATE_CARD_FIELDS,
        field_name="rate card document",
    )
    if value["effective_until"] is not None:
        raise RateCardImportError(
            "effective_until must be null; import a successor card with a later effective_from to end this card"
        )
    if value["currency"] != "USD":
        raise RateCardImportError("currency must be exactly USD")
    entries_value = value["entries"]
    if type(entries_value) is not list or not entries_value:
        raise RateCardImportError("entries must contain at least one entry")
    billing_scope_value = value.get("billing_scope_id")
    billing_scope_id = (
        None if billing_scope_value is None else _exact_string(billing_scope_value, field_name="billing_scope_id")
    )
    try:
        return ProviderRateCard(
            rate_card_id=_exact_string(value["rate_card_id"], field_name="rate_card_id"),
            billing_scope_id=billing_scope_id,
            provider=_exact_string(value["provider"], field_name="provider"),
            source=_exact_string(value["source"], field_name="source"),
            source_version=_exact_string(value["source_version"], field_name="source_version"),
            currency="USD",
            effective_from=_timezone_aware_datetime(value["effective_from"], field_name="effective_from"),
            entries=tuple(_rate_entry(entry, index=index) for index, entry in enumerate(entries_value)),
        )
    except RateCardImportError:
        raise
    except (TypeError, ValueError) as exc:
        raise RateCardImportError(str(exc)) from exc


def load_rate_card(path: Path) -> ProviderRateCard:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RateCardImportError("rate card document could not be read as UTF-8") from exc
    try:
        document = json.loads(
            raw,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_object,
        )
    except RateCardImportError:
        raise
    except json.JSONDecodeError as exc:
        raise RateCardImportError("rate card document is not valid JSON") from exc
    return rate_card_from_document(document)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="Path to one strict JSON provider rate-card document")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Persist the immutable card (the default only validates it)",
    )
    return parser


def _result(card: ProviderRateCard, *, status: str) -> dict[str, object]:
    return {
        "status": status,
        "rate_card_id": card.rate_card_id,
        "provider": card.provider,
        "billing_scope_id": card.billing_scope_id,
        "entries": len(card.entries),
        "digest": card.digest,
    }


async def _run(args: argparse.Namespace) -> int:
    try:
        card = load_rate_card(args.path)
        if args.apply:
            try:
                await insert_provider_rate_card(card)
            finally:
                await close_control_database()
        print(json.dumps(_result(card, status="applied" if args.apply else "validated"), sort_keys=True))
        return 0
    except RateCardImportError as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)}, sort_keys=True), file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - operator output must not expose credentials or connection details
        failure = {"status": "failed", "error": "provider rate card import failed"}
        print(json.dumps(failure, sort_keys=True), file=sys.stderr)
        return 1


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_run(_parser().parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
