from __future__ import annotations

from contextlib import asynccontextmanager
from copy import deepcopy
import hashlib
from types import SimpleNamespace
import uuid

import pytest

from app.artifacts import custom_artifact_service
from framework.artifacts import custom_artifact_prompt
from framework.artifacts.custom_renderer import CustomArtifactAuthoringContext, validate_custom_artifact_runtime_data
from framework.streaming.artifact_parsers import parse_artifact_xml
from framework.tool_results.result_bounding import dumps_tool_message

_SCORECARD_SOURCE = (
    "@surface renewal-scorecard catalog=basic\n\n"
    "@root\n"
    '<Card id="scorecard">\n'
    '  <Text id="risk_value" tone="{{/risk_tone}}">{{/risk_level}}</Text>\n'
    "</Card>"
)

_STATIC_SOURCE = '@surface form catalog=basic\n@root\n<Text id="root">Form</Text>'

# A creation contract must fit the smallest supported tool-result budget in full.
_SMALLEST_MODEL_TOOL_RESULT_CHARS = 8_000


def test_existing_form_schema_accepts_instance_title_but_rejects_other_extra_fields() -> None:
    example = {"member_name": "Alex Riviera", "reason": "Vacation"}
    content = {**example, "title": "Alex Riviera Membership Freeze Form"}
    validate_custom_artifact_runtime_data(example, content, mdx_source=_STATIC_SOURCE)
    with pytest.raises(ValueError, match="unknown: unexpected"):
        validate_custom_artifact_runtime_data(example, {**content, "unexpected": "value"}, mdx_source=_STATIC_SOURCE)
    with pytest.raises(ValueError, match="title"):
        validate_custom_artifact_runtime_data(example, {**example, "title": 42}, mdx_source=_STATIC_SOURCE)
    validate_custom_artifact_runtime_data(example, example, mdx_source=_STATIC_SOURCE)
    validate_custom_artifact_runtime_data({"title": 42}, {"title": 43}, mdx_source=_STATIC_SOURCE)
    with pytest.raises(ValueError, match="finite number"):
        validate_custom_artifact_runtime_data({"title": 42}, {"title": "A different type"}, mdx_source=_STATIC_SOURCE)


def test_teaching_prompt_contains_a_parseable_runtime_envelope() -> None:
    name = "custom_artifact_831d888503f64b859eadf184b64a7e81"
    example = {"studio_name": "QA North & South", "member_count": 42, "notes": 'Growth < 5%; "up"\nNext line'}
    example["records"] = [{"name": f"Record {i}", "description": "Detailed source material " * 50} for i in range(40)]
    example["source_note"] = "Required field after the large array"
    example["shares"] = [{"label": "Not started", "value": 0}, {"label": "Complete", "value": 5}]
    mdx_source = (
        "@surface studio-summary catalog=basic\n\n@root\n"
        '<Column id="root"><Text id="studio">{{/studio_name}}</Text>'
        '<DonutChart id="chart" rows="{{/shares}}" /></Column>'
    )
    before = deepcopy(example)
    prompt = custom_artifact_prompt.build_custom_artifact_mdx_teaching_prompt(
        name=name,
        label="Studio summary",
        description="Summarize studio performance.",
        example_data=example,
        mdx_source=mdx_source,
    )
    start = prompt.index(f"<{name}>\n")
    end = prompt.index(f"</{name}>", start) + len(f"</{name}>")
    content = parse_artifact_xml(name, prompt[start:end])
    assert len(dumps_tool_message(prompt)) <= _SMALLEST_MODEL_TOOL_RESULT_CHARS, (
        "The model must receive the complete creation contract"
    )
    validate_custom_artifact_runtime_data(example, content, mdx_source=mdx_source)
    assert content == {"title": "Studio summary", **example, "records": example["records"][:1]}
    assert example == before


class _Transaction:
    async def __aenter__(self):
        return None

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


class _Session:
    def __init__(self, *scalars):
        self.scalars = list(scalars)
        self.added = []
        self.executed = []
        self.catalog_row = None

    def begin(self):
        return _Transaction()

    async def scalar(self, _query):
        return self.scalars.pop(0)

    async def get(self, _model, _row_id):
        return self.catalog_row

    def add(self, row):
        self.added.append(row)

    async def execute(self, statement):
        self.executed.append(statement)


def _patch_session(monkeypatch: pytest.MonkeyPatch, session: _Session) -> None:
    @asynccontextmanager
    async def _tenant_write_scope(caller_session):
        assert caller_session is None
        async with session.begin():
            yield session

    monkeypatch.setattr(custom_artifact_service, "tenant_write_scope", _tenant_write_scope)


@pytest.mark.parametrize("correct_details", [False, True])
async def test_finalize_uses_authoritative_conversation_metadata(
    monkeypatch: pytest.MonkeyPatch,
    correct_details: bool,
) -> None:
    draft = SimpleNamespace(
        id="draft-1",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-1",
        content={
            "mdx": {
                "catalog_id": "basic",
                "source": (
                    "@surface account-snapshot catalog=basic\n\n"
                    "@root\n"
                    '<Column id="root">\n'
                    '  <Text id="health">{{/health}}</Text>\n'
                    '  <Text id="priority">{{/priority}}</Text>\n'
                    "</Column>"
                ),
            },
            "example_data": {"health": "healthy", "priority": "high"},
        },
        state={},
        updated_at=None,
    )
    conversation = SimpleNamespace(
        scope_partition_key=None,
        origin_metadata={
            "surface": "artifacts_settings",
            "custom_artifact_authoring": {
                "label": "Account snapshot",
                "description": "Summarize account health.",
            },
        },
        updated_at=None,
        replay_version=3,
    )
    session = _Session(draft, conversation)
    _patch_session(monkeypatch, session)
    original_content = draft.content.copy()
    if correct_details:
        conversation.origin_metadata["custom_artifact_authoring"]["description"] = "x" * 1025
        conversation.origin_metadata["source_id"] = "preserved"

    artifact_id = await custom_artifact_service.finalize_custom_artifact_draft(
        "draft-1",
        user_id="auth0|user",
        authoring_context=(
            CustomArtifactAuthoringContext(label="Account snapshot", description="Summarize account health.")
            if correct_details
            else None
        ),
    )

    catalog = session.added[0]
    assert catalog.id == artifact_id
    assert catalog.name == f"custom_artifact_{artifact_id.hex}"
    assert catalog.label == "Account snapshot"
    assert catalog.description == "Summarize account health."
    assert catalog.available is True
    assert catalog.supports_streaming is False
    assert catalog.default_status == "Ready"
    assert catalog.in_progress_status == "Composing"
    assert catalog.mdx_source == draft.content["mdx"]["source"]
    assert catalog.example_data == {"health": "healthy", "priority": "high"}
    assert catalog.actions == {}
    assert "<custom_artifact_" in catalog.body
    assert draft.state["saved"] is True
    assert draft.state["saved_artifact_id"] == str(artifact_id)
    assert conversation.replay_version == 4
    assert len(session.executed) == 1
    assert draft.content == original_content
    if correct_details:
        assert conversation.origin_metadata == {
            "surface": "artifacts_settings",
            "source_id": "preserved",
            "custom_artifact_authoring": {
                "label": "Account snapshot",
                "description": "Summarize account health.",
                "available": True,
            },
        }


async def test_finalize_reports_invalid_authoring_details_without_touching_the_draft(monkeypatch) -> None:
    context = {"label": "Account snapshot", "description": "x" * 1025}
    draft = SimpleNamespace(
        id="draft-1", artifact_type="draft_artifact_renderer", conversation_id="conversation-1", state={}, content={}
    )
    conversation = SimpleNamespace(
        scope_partition_key=None,
        origin_metadata={"surface": "artifacts_settings", "custom_artifact_authoring": context},
    )
    session = _Session(draft, conversation)
    _patch_session(monkeypatch, session)
    with pytest.raises(custom_artifact_service.CustomArtifactDraftAuthoringDetailsError) as exc:
        await custom_artifact_service.finalize_custom_artifact_draft("draft-1", user_id="auth0|user")
    assert exc.value.authoring_context == context
    assert draft.state == {}
    assert conversation.origin_metadata["custom_artifact_authoring"] == context
    assert session.added == []
    assert session.executed == []


def test_teaching_prompt_constrains_every_enum_bound_key_and_stays_silent_otherwise() -> None:
    source = (
        "@surface renewal-scorecard catalog=basic\n\n"
        "@root\n"
        '<Column id="root">\n'
        '  <Text id="heading" variant="{{/heading_variant}}">{{/account_name}}</Text>\n'
        '  <Text id="risk" tone="{{/risk_tone}}">{{/risk_level}}</Text>\n'
        "</Column>"
    )

    prompt = custom_artifact_prompt.build_custom_artifact_mdx_teaching_prompt(
        name="custom_artifact_abc",
        label="Renewal scorecard",
        description="Summarize renewal risk for one account.",
        mdx_source=source,
        example_data={
            "account_name": "Acme Corp.",
            "heading_variant": "h2",
            "risk_level": "Medium",
            "risk_tone": "warning",
        },
    )

    assert "# Renewal scorecard" in prompt
    assert "Summarize renewal risk for one account." in prompt
    assert "- `heading_variant` must be exactly one of: h1, h2, h3, caption, body, eyebrow, monospace" in prompt
    assert "- `risk_tone` must be exactly one of: neutral, positive, warning, critical, info" in prompt
    assert "Never copy the example's choice when your content means something else." in prompt
    assert "account_name` must be exactly one of" not in prompt

    unconstrained = custom_artifact_prompt.build_custom_artifact_mdx_teaching_prompt(
        name="custom_artifact_abc",
        label="Renewal scorecard",
        description="Summarize renewal risk for one account.",
        mdx_source=_SCORECARD_SOURCE.replace(' tone="{{/risk_tone}}"', ""),
        example_data={"risk_level": "Medium"},
    )

    assert "must be exactly one of" not in unconstrained


def test_custom_artifact_authoring_context_defaults_to_available() -> None:
    context = CustomArtifactAuthoringContext.model_validate(
        {
            "label": "Account snapshot",
            "description": "Summarize account health.",
        }
    )

    assert context.available is True


async def test_finalize_rejects_legacy_renderer_drafts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = SimpleNamespace(
        id="draft-legacy",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-legacy",
        content={
            "render_spec": {
                "version": 1,
                "sections": [
                    {
                        "key": "summary",
                        "title": "Summary",
                        "fields": [
                            {"key": "title", "label": "Title", "kind": "text"},
                            {
                                "key": "amount",
                                "label": "Amount",
                                "kind": "currency",
                                "currency": "USD",
                            },
                        ],
                    }
                ],
            },
            "example_content": {"title": "Renewal", "amount": 240000},
        },
        state={},
        updated_at=None,
    )
    conversation = SimpleNamespace(
        scope_partition_key=None,
        origin_metadata={
            "surface": "artifacts_settings",
            "custom_artifact_authoring": {
                "label": "Renewal summary",
                "description": "Summarize a renewal.",
            },
        },
        updated_at=None,
        replay_version=1,
    )
    session = _Session(draft, conversation)
    _patch_session(monkeypatch, session)

    with pytest.raises(custom_artifact_service.CustomArtifactDraftInvalidError, match="definition is invalid"):
        await custom_artifact_service.finalize_custom_artifact_draft(
            "draft-legacy",
            user_id="auth0|user",
        )


@pytest.mark.parametrize("catalog_active", [False, True])
async def test_finalize_retry_returns_existing_catalog_row(
    monkeypatch: pytest.MonkeyPatch,
    catalog_active: bool,
) -> None:
    artifact_id = uuid.uuid4()
    draft = SimpleNamespace(
        id="draft-1",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-1",
        content={},
        state={
            "saved": True,
            "saved_at": "2026-07-16T12:00:00+00:00",
            "saved_artifact_id": str(artifact_id),
        },
    )
    session = _Session(draft)
    session.catalog_row = SimpleNamespace(is_active=catalog_active)
    _patch_session(monkeypatch, session)

    result = await custom_artifact_service.finalize_custom_artifact_draft(
        "draft-1",
        user_id="auth0|user",
    )

    assert result == artifact_id
    assert session.added == []
    assert session.executed == []


async def test_finalize_rejects_drafts_outside_artifact_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = SimpleNamespace(
        id="draft-1",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-1",
        content={},
        state={},
    )
    conversation = SimpleNamespace(scope_partition_key=None, origin_metadata={"surface": "playground"})
    _patch_session(monkeypatch, _Session(draft, conversation))

    with pytest.raises(
        custom_artifact_service.CustomArtifactDraftInvalidError,
        match="not created from Artifacts settings",
    ):
        await custom_artifact_service.finalize_custom_artifact_draft(
            "draft-1",
            user_id="auth0|user",
        )


def _pinned_teaching_prompt(monkeypatch, *, contracts: dict, assets: bool, constrained: dict) -> str:
    monkeypatch.setattr(custom_artifact_prompt, "validate_custom_artifact_runtime_data", lambda *_a, **_k: None)
    monkeypatch.setattr(custom_artifact_prompt, "component_data_contracts", lambda _source: contracts)
    monkeypatch.setattr(custom_artifact_prompt, "a2mdx_asset_references", lambda *_a: ["file"] if assets else [])
    monkeypatch.setattr(custom_artifact_prompt, "enum_bound_data_keys", lambda _source: constrained)
    return custom_artifact_prompt.build_custom_artifact_mdx_teaching_prompt(
        name="custom_artifact_pinned",
        label="Pinned label",
        description="Pinned description.",
        example_data={"rows": [{"a": 1}, {"a": 2}], "note": "x"},
        mdx_source=_STATIC_SOURCE,
    )


@pytest.mark.parametrize(
    ("contracts", "assets", "constrained", "expected_sha256"),
    [
        ({}, False, {}, "d9a4bc63b4dab35f56998850049f9f88cc2388963a57f3d17eb3703094bdabeb"),
        (
            {
                key: {f"{key.lower()}_rows"}
                for key in ("Calendar", "Table", "Table.columns", "Timeline", "Kanban", "Map", "Map.regions", "Diagram")
            },
            True,
            {"tone": ["neutral", "positive"], "variant": ["h1"]},
            "7db25af447a22e30fae54831449783e686da3c5031b201874635441cd5ce8f18",
        ),
        (
            {"Table": {"table_rows"}, "Map": {"places"}},
            False,
            {},
            "d6a4315c649a9672ba9ef38f5584e4ce547985127c73f37074595b56adb0f2b1",
        ),
    ],
)
def test_teaching_prompt_text_is_pinned(monkeypatch, contracts, assets, constrained, expected_sha256) -> None:
    """Pin the exact prompt bytes for every contract section so prompt-text refactors stay byte-identical."""

    prompt = _pinned_teaching_prompt(monkeypatch, contracts=contracts, assets=assets, constrained=constrained)
    assert hashlib.sha256(prompt.encode()).hexdigest() == expected_sha256
