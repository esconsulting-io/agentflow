from scripts.render_api_contract_comment import COMMENT_MARKER, extract_impacted_endpoints, render_comment

BREAKING_REPORT = """2 changes: 1 error, 1 warning, 0 info
error [api-removed-without-deprecation] at base-openapi.json
    in API GET /api/v1/agents/{agent_id}
        api removed without deprecation
warning [request-property-became-required] at revision-openapi.json
    in API POST /api/v1/agents
        property 'name' became required
error [another-change] at revision-openapi.json
    in API GET /api/v1/agents/{agent_id}
        another change on the same operation
"""


def test_extract_impacted_endpoints_deduplicates_and_sorts() -> None:
    assert extract_impacted_endpoints(BREAKING_REPORT) == [
        ("POST", "/api/v1/agents"),
        ("GET", "/api/v1/agents/{agent_id}"),
    ]


def test_render_comment_warns_with_impacted_endpoint_list() -> None:
    comment = render_comment(BREAKING_REPORT, "https://github.example/runs/123")

    assert comment.startswith(COMMENT_MARKER)
    assert "> [!CAUTION]" in comment
    assert "Potentially destructive `/api/v1` API contract changes detected" in comment
    assert "### Impacted endpoints (2)" in comment
    assert "- `POST /api/v1/agents`" in comment
    assert "- `GET /api/v1/agents/{agent_id}`" in comment
    assert "This check is advisory" in comment


def test_render_comment_marks_previously_reported_changes_as_resolved() -> None:
    comment = render_comment("No breaking changes\n", "https://github.example/runs/456")

    assert comment.startswith(COMMENT_MARKER)
    assert "> [!NOTE]" in comment
    assert "no longer contains potentially destructive" in comment
    assert "Impacted endpoints" not in comment


def test_render_comment_escapes_report_html() -> None:
    report = """1 changes: 1 error, 0 warning, 0 info
error [schema-change]
    in API PATCH /api/v1/settings
        schema changed from <string> to <object>
"""

    comment = render_comment(report, "https://github.example/runs/789")

    assert "schema changed from &lt;string&gt; to &lt;object&gt;" in comment
    assert "schema changed from <string> to <object>" not in comment
