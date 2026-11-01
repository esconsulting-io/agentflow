from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context
from framework.database.base import WikiDirectoryTreeEntryData, WikiPageData, WikiPageTreeEntryData
from framework.exceptions import ToolError, ToolValidationError
from framework.wiki import (
    WikiPageConflict,
    WikiPageMoveCollision,
    WikiPageNotFound,
    WikiSearchMatch,
    WikiSearchPage,
    WikiTreePage,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.wiki import wiki_tools

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _schema_branch(schema: dict, field_name: str, schema_type: str) -> dict:
    field = schema["properties"][field_name]
    declared = field.get("type")
    # Optional fields are emitted as ``type: [X, "null"]`` after schema
    # compaction; the constraints stay on the same object.
    if declared == schema_type or (isinstance(declared, list) and schema_type in declared):
        return field
    for branch in field.get("anyOf", []):
        if isinstance(branch, dict) and branch.get("type") == schema_type:
            return branch
    raise AssertionError(f"No {schema_type} branch for {field_name}: {field}")


@pytest.fixture(autouse=True)
def _context():
    clear_context()
    set_full_context_fixture(
        bearer_token=None, tenant_id="t1", user_id=canonical_test_user_id("u1"), agent_id="agent-main"
    )
    yield
    clear_context()


def _page(content: str = "# Home") -> WikiPageData:
    now = datetime(2026, 5, 24, 12, 0, 0)
    return WikiPageData(
        owner_user_id=canonical_test_user_id("u1"), path="home.md", content=content, created_at=now, updated_at=now
    )


async def test_load_wiki_lists_immediate_tree_entries() -> None:
    now = datetime(2026, 5, 24, 12, 0, 0)
    rows = [
        WikiDirectoryTreeEntryData(path="projects", page_count=2),
        WikiPageTreeEntryData(
            path="home.md",
            size_chars=6,
            created_at=now,
            updated_at=now,
        ),
    ]
    page = WikiTreePage(entries=rows, next_cursor="next-page", has_more=True)
    with patch.object(wiki_tools, "list_wiki_tree_page", new=AsyncMock(return_value=page)) as mock_list:
        result = await wiki_tools.load_wiki(action="list", path=None)

    mock_list.assert_awaited_once_with(canonical_test_user_id("u1"), directory=None, cursor=None, limit=20)
    assert "projects/ (2 pages)" in result
    assert "home.md (6 chars" in result
    assert "has_more: true" in result
    assert "next_cursor: next-page" in result
    assert "continuation:" in result


async def test_load_wiki_lists_nested_directory() -> None:
    row = WikiPageTreeEntryData(
        path="projects/acme.md",
        size_chars=6,
        created_at=datetime(2026, 5, 24, 12, 0, 0),
        updated_at=datetime(2026, 5, 24, 12, 0, 0),
    )
    page = WikiTreePage(entries=[row], next_cursor=None, has_more=False)
    with patch.object(wiki_tools, "list_wiki_tree_page", new=AsyncMock(return_value=page)) as mock_list:
        result = await wiki_tools.load_wiki(action="list", path="projects", cursor="current-page")

    mock_list.assert_awaited_once_with(
        canonical_test_user_id("u1"), directory="projects", cursor="current-page", limit=20
    )
    assert "projects/acme.md (6 chars" in result
    assert "has_more: false" in result
    assert "next_cursor: null" in result


async def test_load_wiki_rejects_directory_path_on_read_before_lookup() -> None:
    """Obs regression: action='read' with directory paths like 'automations'/'data'.

    Deletion test: if the tool soft-redirects to list, or only surfaces the generic
    service ValueError 'wiki page paths must end with .md' without the read/list
    contract, this fails. Lookup must not run for a non-.md read path.
    """
    with (
        patch.object(wiki_tools, "get_wiki_page", new=AsyncMock()) as mock_get,
        pytest.raises(ToolError, match="action='list'") as exc_info,
    ):
        await wiki_tools.load_wiki(action="read", path="automations")

    mock_get.assert_not_awaited()
    assert exc_info.value.tool_name == "load_wiki"
    assert "must end with .md" in str(exc_info.value)


async def test_load_wiki_missing_page_raises_not_found() -> None:
    """Missing pages must fail loudly — not soft-succeed as a plain string result."""
    with (
        patch.object(wiki_tools, "get_wiki_page", new=AsyncMock(return_value=None)),
        pytest.raises(ToolError, match="Wiki page not found: missing.md") as exc_info,
    ):
        await wiki_tools.load_wiki(action="read", path="missing.md")

    assert exc_info.value.error_type == "WIKI_PAGE_NOT_FOUND"
    assert exc_info.value.is_retryable is False


async def test_load_wiki_reads_page() -> None:
    with patch.object(wiki_tools, "get_wiki_page", new=AsyncMock(return_value=_page())):
        result = await wiki_tools.load_wiki(action="read", path="home.md")

    assert "path: home.md" in result
    assert "# Home" in result


async def test_load_wiki_defaults_to_home_page_read() -> None:
    with patch.object(wiki_tools, "get_wiki_page", new=AsyncMock(return_value=_page())) as mock_get:
        result = await wiki_tools.load_wiki()

    mock_get.assert_awaited_once_with(canonical_test_user_id("u1"), "home.md")
    assert "path: home.md" in result


async def test_load_wiki_searches_pages() -> None:
    search_page = WikiSearchPage(
        matches=[
            WikiSearchMatch(
                path="home.md",
                line_number=2,
                snippet="Decision: ship",
                match_type="content",
            )
        ],
        next_cursor=None,
        has_more=False,
    )
    with patch.object(wiki_tools, "search_wiki", new=AsyncMock(return_value=search_page)) as mock_search:
        result = await wiki_tools.load_wiki(action="search", query="ship", limit=5)

    mock_search.assert_awaited_once_with(canonical_test_user_id("u1"), "ship", directory=None, cursor=None, limit=5)
    assert result == "matches:\n- home.md:2: Decision: ship\nhas_more: false\nnext_cursor: null"


async def test_load_wiki_search_uses_cursor_and_returns_continuation() -> None:
    search_page = WikiSearchPage(
        matches=[WikiSearchMatch(path="home.md", line_number=1, snippet="ship", match_type="content")],
        next_cursor="next-search-page",
        has_more=True,
    )
    with patch.object(wiki_tools, "search_wiki", new=AsyncMock(return_value=search_page)) as mock_search:
        result = await wiki_tools.load_wiki(
            action="search",
            query="ship",
            cursor="current-search-page",
            limit=5,
        )

    mock_search.assert_awaited_once_with(
        canonical_test_user_id("u1"),
        "ship",
        directory=None,
        cursor="current-search-page",
        limit=5,
    )
    assert "has_more: true" in result
    assert "next_cursor: next-search-page" in result
    assert "action='search'" in result


@pytest.mark.parametrize(
    ("arguments", "error_type"),
    [
        # Exact arguments GPT-5.4-mini sent on tenant syncly eval runs (2026-09-27) before giving up.
        ({"action": "read", "path": "projects/launch.md", "limit": 20, "query": "/", "cursor": "/"}, "value_error"),
        ({"action": "read", "cursor": "next-page"}, "value_error"),
        ({"action": "search"}, "value_error"),
        ({"action": "search", "query": "   "}, "string_pattern_mismatch"),
    ],
)
async def test_load_wiki_rejects_inapplicable_arguments_at_the_tool_boundary(
    arguments: dict[str, object], error_type: str
) -> None:
    """Fails when search/list-only or missing load_wiki arguments pass validation.

    Mocked eval-environment tools never run the tool body, so this boundary is the only enforcement there.
    """
    with pytest.raises(ToolValidationError) as exc_info:
        wiki_tools.load_wiki.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == [error_type]


async def test_load_wiki_accepts_null_placeholders_for_inapplicable_arguments() -> None:
    arguments = {"action": "read", "path": "projects/launch.md", "limit": 20, "query": None, "cursor": None}

    assert wiki_tools.load_wiki.get().validate_parameters(arguments) == arguments


async def test_load_wiki_rejects_limit_over_tool_cap() -> None:
    with pytest.raises(ToolError, match="limit cannot exceed"):
        await wiki_tools.load_wiki(action="list", limit=wiki_tools.MAX_WIKI_SEARCH_MATCHES + 1)


async def test_wiki_tool_schemas_are_bounded_and_explicit() -> None:
    """Fails when the provider-facing load_wiki schema drops parameter descriptions or applicability rules."""
    assert wiki_tools.load_wiki.get().get_tool_definition()["function"]["parameters"] == {
        "type": "object",
        "properties": {
            "action": {
                "default": "read",
                "description": 'One of "read", "list", or "search".',
                "enum": ["read", "list", "search"],
                "type": "string",
            },
            "path": {
                "maxLength": wiki_tools.MAX_WIKI_PATH_CHARS,
                "minLength": 1,
                "type": ["string", "null"],
                "default": None,
                "description": (
                    "Page path for read, or directory path for list/search. "
                    'If omitted with action="read", reads home.md.'
                ),
            },
            "query": {
                "maxLength": wiki_tools.MAX_WIKI_SEARCH_QUERY_CHARS,
                "pattern": "\\S",
                "type": ["string", "null"],
                "default": None,
                "description": "Search term. Required when action is 'search'; otherwise omit it or pass null.",
            },
            "cursor": {
                "maxLength": wiki_tools.MAX_WIKI_SEARCH_CURSOR_CHARS,
                "minLength": 1,
                "type": ["string", "null"],
                "default": None,
                "description": (
                    "Opaque continuation cursor returned by a prior list/search call. "
                    "Only valid when action is one of 'list', 'search'; otherwise omit it or pass null."
                ),
            },
            "limit": {
                "default": 20,
                "description": "Maximum list/search rows to return. Must be between 1 and 50.",
                "maximum": wiki_tools.MAX_WIKI_SEARCH_MATCHES,
                "minimum": 1,
                "type": "integer",
            },
        },
        "required": [],
    }

    write_schema = wiki_tools.write_wiki.get().input_schema_openai
    assert write_schema["properties"]["path"]["maxLength"] == wiki_tools.MAX_WIKI_PATH_CHARS
    assert write_schema["properties"]["content"]["maxLength"] == wiki_tools.MAX_WIKI_PAGE_CHARS
    expected_branch = _schema_branch(write_schema, "expected_updated_at", "string")
    assert expected_branch["maxLength"] == wiki_tools.MAX_WIKI_UPDATED_AT_CHARS
    assert expected_branch["pattern"] == wiki_tools.WIKI_EXPECTED_UPDATED_AT_PATTERN

    move_schema = wiki_tools.move_wiki.get().input_schema_openai
    assert move_schema["properties"]["source_path"]["maxLength"] == wiki_tools.MAX_WIKI_PATH_CHARS
    assert move_schema["properties"]["destination_path"]["maxLength"] == wiki_tools.MAX_WIKI_PATH_CHARS
    assert move_schema["properties"]["expected_updated_at"]["pattern"] == wiki_tools.WIKI_EXPECTED_UPDATED_AT_PATTERN

    delete_schema = wiki_tools.delete_wiki.get().input_schema_openai
    assert delete_schema["properties"]["path"]["maxLength"] == wiki_tools.MAX_WIKI_PATH_CHARS
    assert delete_schema["properties"]["expected_updated_at"]["pattern"] == wiki_tools.WIKI_EXPECTED_UPDATED_AT_PATTERN


async def test_write_wiki_conflict_message_for_existing_page_without_cas() -> None:
    with patch.object(wiki_tools, "upsert_wiki_page", new=AsyncMock(side_effect=WikiPageConflict("conflict"))):
        result = await wiki_tools.write_wiki("home.md", "# Home")

    assert "page already exists" in result


async def test_write_wiki_saves_page_with_expected_updated_at() -> None:
    with patch.object(wiki_tools, "upsert_wiki_page", new=AsyncMock(return_value=_page())) as mock_write:
        result = await wiki_tools.write_wiki("home.md", "# Home", expected_updated_at="2026-05-24T12:00:00")

    assert "Wiki page saved: home.md" in result
    assert mock_write.await_args.kwargs["expected_updated_at"] == datetime(2026, 5, 24, 12, 0, 0)


async def test_edit_wiki_conflict_message() -> None:
    with patch.object(wiki_tools, "edit_wiki_page", new=AsyncMock(side_effect=WikiPageConflict("conflict"))):
        result = await wiki_tools.edit_wiki(
            "home.md",
            "old",
            "new",
            expected_updated_at="2026-05-24T12:00:00",
        )

    assert "conflicted" in result


async def test_edit_wiki_not_found_message() -> None:
    with patch.object(wiki_tools, "edit_wiki_page", new=AsyncMock(side_effect=WikiPageNotFound("missing"))):
        result = await wiki_tools.edit_wiki(
            "home.md",
            "old",
            "new",
            expected_updated_at="2026-05-24T12:00:00",
        )

    assert "page not found" in result


async def test_move_wiki_preserves_cas_contract_and_returns_new_timestamp() -> None:
    moved = _page()
    moved = moved.model_copy(
        update={
            "path": "archive/home.md",
            "updated_at": datetime(2026, 5, 24, 12, 5, 0),
        }
    )
    with patch.object(wiki_tools, "move_wiki_page", new=AsyncMock(return_value=moved)) as mock_move:
        result = await wiki_tools.move_wiki(
            "home.md",
            "archive/home.md",
            expected_updated_at="2026-05-24T12:00:00",
        )

    mock_move.assert_awaited_once_with(
        canonical_test_user_id("u1"),
        "home.md",
        "archive/home.md",
        expected_updated_at=datetime(2026, 5, 24, 12, 0, 0),
    )
    assert "Wiki page moved: home.md -> archive/home.md" in result
    assert "created_at: 2026-05-24T12:00:00" in result
    assert "updated_at: 2026-05-24T12:05:00" in result


@pytest.mark.parametrize(
    ("error", "expected_message"),
    [
        (WikiPageMoveCollision("collision"), "destination page already exists"),
        (WikiPageConflict("stale"), "concurrent source update"),
        (WikiPageNotFound("missing"), "source page not found"),
    ],
)
async def test_move_wiki_returns_exact_rejection_messages(error: Exception, expected_message: str) -> None:
    with patch.object(wiki_tools, "move_wiki_page", new=AsyncMock(side_effect=error)):
        result = await wiki_tools.move_wiki(
            "home.md",
            "archive/home.md",
            expected_updated_at="2026-05-24T12:00:00",
        )

    assert expected_message in result


async def test_delete_wiki_success_and_conflict_messages() -> None:
    with patch.object(wiki_tools, "delete_wiki_page", new=AsyncMock(return_value=None)) as mock_delete:
        result = await wiki_tools.delete_wiki("home.md", expected_updated_at="2026-05-24T12:00:00")

    assert result == "Wiki page deleted: home.md"
    assert mock_delete.await_args.kwargs["expected_updated_at"] == datetime(2026, 5, 24, 12, 0, 0)

    with patch.object(wiki_tools, "delete_wiki_page", new=AsyncMock(side_effect=WikiPageConflict("conflict"))):
        result = await wiki_tools.delete_wiki("home.md", expected_updated_at="2026-05-24T12:00:00")
    assert "conflicted" in result

    with patch.object(wiki_tools, "delete_wiki_page", new=AsyncMock(side_effect=WikiPageNotFound("missing"))):
        result = await wiki_tools.delete_wiki("home.md", expected_updated_at="2026-05-24T12:00:00")
    assert "page not found" in result


async def test_wiki_tools_require_user_context() -> None:
    clear_context()
    with pytest.raises(ToolError, match="requires user_id context"):
        await wiki_tools.load_wiki(action="list")


async def test_tool_error_inputs_omit_wiki_page_text() -> None:
    inputs = {
        "path": "home.md",
        "content": "secret content",
        "old_text": "old secret",
        "new_text": "new secret",
        "expected_updated_at": "2026-05-24T12:00:00",
    }

    safe_inputs = wiki_tools._safe_tool_inputs(inputs)

    assert safe_inputs["path"] == "home.md"
    assert safe_inputs["content"] == "<omitted 14 chars>"
    assert safe_inputs["old_text"] == "<omitted 10 chars>"
    assert safe_inputs["new_text"] == "<omitted 10 chars>"
