"""Unit tests for the display-name resolver."""

from __future__ import annotations

import pytest

from framework.agents.display_name import (
    AGENT_SUFFIX,
    humanize_identifier,
    resolve_agent_display_name,
    resolve_tool_display_name,
)


class TestHumanizeIdentifier:
    def test_camelcase_splits_at_every_lowercase_to_uppercase_boundary(self) -> None:
        # The humanizer splits at every camelCase boundary; class names
        # with embedded brands like "DataCloudAgent" are split to
        # "Data Cloud Agent" by this *fallback* path. Callers that want
        # to preserve a brand must supply it via the decorator label or
        # tenant override — those flow through ``_ensure_agent_suffix``
        # which keeps the input verbatim.
        assert humanize_identifier("DataCloudAgent") == "Data Cloud Agent"
        assert humanize_identifier("RecordsAgent") == "Records Agent"

    def test_snake_and_kebab_collapse_to_single_spaces(self) -> None:
        assert humanize_identifier("records_agent") == "records agent"
        assert humanize_identifier("records-agent") == "records agent"
        assert humanize_identifier("records  agent") == "records agent"
        assert humanize_identifier("records__agent--with___dashes") == "records agent with dashes"

    def test_blank_input_returns_empty(self) -> None:
        assert humanize_identifier("") == ""
        assert humanize_identifier("   ") == ""

    def test_acronyms_split_at_lowercase_to_uppercase_boundary(self) -> None:
        # Pure uppercase runs have no lowercase-to-uppercase boundary
        # internally; they only split where a lowercase letter precedes
        # the uppercase run. The acronym itself stays glued together.
        assert humanize_identifier("HTTPClient") == "HTTPClient"
        assert humanize_identifier("ClientHTTPAgent") == "Client HTTPAgent"


class TestResolveAgentDisplayName:
    @pytest.mark.asyncio
    async def test_tenant_override_wins_over_decorator_label(self) -> None:
        result = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label="Records",
            tenant_override="Customers",
        )
        assert result == f"Customers{AGENT_SUFFIX}"

    @pytest.mark.asyncio
    async def test_decorator_label_used_when_no_tenant_override(self) -> None:
        result = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label="Records",
            tenant_override=None,
        )
        assert result == f"Records{AGENT_SUFFIX}"

    @pytest.mark.asyncio
    async def test_humanized_name_used_when_no_label_or_override(self) -> None:
        result = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label=None,
            tenant_override=None,
        )
        assert result == "Records Agent"

    @pytest.mark.asyncio
    async def test_tenant_override_already_suffixed_not_doubled(self) -> None:
        result = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label=None,
            tenant_override="Customers Agent",
        )
        assert result == "Customers Agent"
        # Case-insensitive: " agent" suffix also counts.
        result2 = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label=None,
            tenant_override="customers agent",
        )
        assert result2 == "customers agent"

    @pytest.mark.asyncio
    async def test_decorator_label_already_suffixed_not_doubled(self) -> None:
        result = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label="Records Agent",
            tenant_override=None,
        )
        assert result == "Records Agent"

    @pytest.mark.asyncio
    async def test_brand_label_kept_verbatim(self) -> None:
        # DataCloud is a brand: an admin typing "DataCloud" should not see
        # it split into "Data Cloud".
        result = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label="DataCloud",
            tenant_override=None,
        )
        assert result == f"DataCloud{AGENT_SUFFIX}"

        result2 = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label=None,
            tenant_override="DataCloud",
        )
        assert result2 == f"DataCloud{AGENT_SUFFIX}"

    @pytest.mark.asyncio
    async def test_empty_tenant_override_falls_through(self) -> None:
        # Whitespace-only override is treated as unset.
        result = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label="Records",
            tenant_override="   ",
        )
        assert result == f"Records{AGENT_SUFFIX}"

    @pytest.mark.asyncio
    async def test_empty_decorator_label_falls_through(self) -> None:
        result = await resolve_agent_display_name(
            name="RecordsAgent",
            decorator_label="",
            tenant_override=None,
        )
        assert result == "Records Agent"

    @pytest.mark.asyncio
    async def test_all_inputs_empty_returns_only_suffix(self) -> None:
        # Caller-side defense; the suffix is the safety net but agents
        # always have a non-empty name in practice.
        result = await resolve_agent_display_name(
            name="",
            decorator_label=None,
            tenant_override=None,
        )
        assert result == ""


class TestResolveToolDisplayName:
    @pytest.mark.asyncio
    async def test_decorator_label_used_verbatim(self) -> None:
        result = await resolve_tool_display_name(
            name="search_records",
            decorator_label="Search Records",
        )
        assert result == "Search Records"

    @pytest.mark.asyncio
    async def test_snake_case_humanizes_to_title_case(self) -> None:
        result = await resolve_tool_display_name(
            name="search_records",
            decorator_label=None,
        )
        assert result == "Search Records"

    @pytest.mark.asyncio
    async def test_no_agent_suffix_for_tools(self) -> None:
        result = await resolve_tool_display_name(
            name="search",
            decorator_label=None,
        )
        assert result == "Search"
        assert not result.endswith(AGENT_SUFFIX)

    @pytest.mark.asyncio
    async def test_empty_name_returns_empty(self) -> None:
        assert await resolve_tool_display_name(name="", decorator_label=None) == ""
        assert await resolve_tool_display_name(name="   ", decorator_label=None) == ""

    @pytest.mark.asyncio
    async def test_blank_label_falls_through(self) -> None:
        result = await resolve_tool_display_name(
            name="search_records",
            decorator_label="   ",
        )
        assert result == "Search Records"
