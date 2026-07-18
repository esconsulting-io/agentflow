"""Unit tests for the create-time guardrail selection validator.

``validate_guardrail_ids`` is the boundary that turns a requested guardrail
selection into the exact catalog UUIDs seeded on the create transaction. It must
defer to the default set when nothing is selected and reject unknown or
catalog-hidden slugs loudly (mirroring the ``PUT`` assign 409 contract) so a bad
selection rolls the whole create back.
"""

from __future__ import annotations

import pytest

from framework.services.subagent_service import validate_guardrail_ids

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _CatalogDB:
    """Minimal ``get_db_guardrail`` stand-in over an in-memory catalog."""

    def __init__(self, rows: dict[str, dict[str, object]]) -> None:
        self._rows = rows

    async def get_db_guardrail(self, *, slug: str) -> dict[str, object] | None:
        return self._rows.get(slug)


_ROWS = {
    "pii_detection": {"id": "11111111-1111-1111-1111-111111111111", "available_in_catalog": True},
    "adherence_detection": {"id": "22222222-2222-2222-2222-222222222222", "available_in_catalog": True},
    "hidden_guardrail": {"id": "33333333-3333-3333-3333-333333333333", "available_in_catalog": False},
}


@pytest.mark.asyncio
async def test_none_selection_defers_to_defaults() -> None:
    # None signals "seed the shipped default set"; validation returns None so the
    # seeder takes its default branch.
    assert await validate_guardrail_ids(_CatalogDB(_ROWS), None) is None


@pytest.mark.asyncio
async def test_empty_selection_returns_empty_list() -> None:
    # An explicit empty selection is honored literally (bind no guardrails).
    assert await validate_guardrail_ids(_CatalogDB(_ROWS), []) == []


@pytest.mark.asyncio
async def test_selected_slugs_resolve_to_catalog_uuids_in_order() -> None:
    resolved = await validate_guardrail_ids(_CatalogDB(_ROWS), ["adherence_detection", "pii_detection"])
    assert resolved == [
        "22222222-2222-2222-2222-222222222222",
        "11111111-1111-1111-1111-111111111111",
    ]


@pytest.mark.asyncio
async def test_unknown_slug_is_rejected_loudly() -> None:
    with pytest.raises(ValueError, match="not found"):
        await validate_guardrail_ids(_CatalogDB(_ROWS), ["does_not_exist"])


@pytest.mark.asyncio
async def test_catalog_hidden_slug_is_rejected_loudly() -> None:
    with pytest.raises(ValueError, match="unavailable in the catalog"):
        await validate_guardrail_ids(_CatalogDB(_ROWS), ["hidden_guardrail"])
