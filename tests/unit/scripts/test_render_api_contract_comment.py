from scripts.render_api_contract_comment import COMMENT_MARKER, render_comment

BREAKING_REPORT = """2 changes: 1 error, 1 warning, 0 info
error [api-removed-without-deprecation] at base-openapi.json
    in API GET /api/v1/agents/{agent_id}
        api removed without deprecation
warning [request-property-became-required] at revision-openapi.json
    in API POST /api/v1/agents
        property 'name' now requires <object>
error [another-change] at revision-openapi.json
    in API GET /api/v1/agents/{agent_id}
        another change on the same operation
"""


def test_report_identifies_each_affected_operation_once_and_escapes_provider_output() -> None:
    comment = render_comment(BREAKING_REPORT, "https://github.example/runs/123")

    assert comment.startswith(COMMENT_MARKER)
    assert comment.count("- `POST /api/v1/agents`") == 1
    assert comment.count("- `GET /api/v1/agents/{agent_id}`") == 1
    assert "&lt;object&gt;" in comment and "<object>" not in comment


def test_clean_report_replaces_the_warning_under_the_same_comment_marker() -> None:
    comment = render_comment("No breaking changes\n", "https://github.example/runs/456")

    assert comment.startswith(COMMENT_MARKER)
    assert "no longer contains potentially destructive" in comment
    assert "[!CAUTION]" not in comment
