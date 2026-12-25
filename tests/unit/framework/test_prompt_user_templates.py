from __future__ import annotations

from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.prompts.user_templates import (
    prompt_template_values,
    render_prompt_block_templates,
    render_user_prompt_template,
    validate_user_prompt_template,
)
from agentflow_core.utils.prompt_errors import PromptBlockContractError
from tests.fixtures.prompt_blocks import prompt_block_row


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("", "non-blank string"),
        ("{{ missing }}", "Unknown prompt template variables"),
        ("{% if user_name %}hello{% endif %}", "cannot use If"),
        ("{{ user_name | upper }}", "cannot use Filter"),
        ("{{ user_name.email }}", "cannot use Getattr"),
        ("{{ user_name() }}", "cannot use Call"),
    ],
)
def test_user_templates_reject_non_scalar_jinja_features(source: str, message: str) -> None:
    with pytest.raises(PromptBlockContractError, match=message):
        validate_user_prompt_template(source)


def test_user_template_requires_missing_always_available_values() -> None:
    with pytest.raises(PromptBlockContractError, match=r"Missing prompt template variables: \['user_id'\]"):
        render_user_prompt_template("Hello {{ user_name }} ({{ user_id }})", {"user_name": "Ada"})


def test_user_template_renders_absent_contextual_values_as_empty() -> None:
    rendered = render_user_prompt_template(
        "Hello {{ user_name }} at {{ user_email }}!",
        {"user_name": "Ada", "user_email": None},
    )

    assert rendered == "Hello Ada at !"


def test_user_template_renders_only_declared_values() -> None:
    rendered = render_user_prompt_template(
        "Hello {{ user_name }} from {{ tenant_name }}",
        {"user_name": "Ada", "tenant_name": "Contoso", "unused": "ignored"},
    )

    assert rendered == "Hello Ada from Contoso"


def test_prompt_template_values_expose_raw_runtime_scalars_for_single_render_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentflow_core.prompts.user_templates as user_templates

    monkeypatch.setattr(user_templates, "get_user_id", lambda: 'user-<admin>&"')
    request_context = RuntimeContext(
        memory_enabled=True,
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        user_company="<Contoso>",
        user_timezone='America/New_York"',
        user_name="<script>alert(1)</script>",
        user_email="ada+test@example.com&admin=true",
    )

    values = prompt_template_values(agent_name="<Agent>", request_context=request_context)

    assert values == {
        "agent_name": "<Agent>",
        "tenant_name": "<Contoso>",
        "user_id": 'user-<admin>&"',
        "client_timezone": 'America/New_York"',
        "user_name": "<script>alert(1)</script>",
        "user_email": "ada+test@example.com&admin=true",
    }

    assert render_user_prompt_template("{{ user_name }}", values) == "&lt;script&gt;alert(1)&lt;/script&gt;"
    rendered = render_user_prompt_template('<user id="{{ user_id }}">{{ user_email }}</user>', values)
    element = ElementTree.fromstring(rendered)
    assert element.attrib == {"id": values["user_id"]}
    assert element.text == values["user_email"]


def test_prompt_template_values_hide_user_context_for_delegated_invocations(monkeypatch) -> None:
    import agentflow_core.prompts.user_templates as user_templates

    monkeypatch.setattr(user_templates, "get_user_id", lambda: "user-123")
    values = prompt_template_values(
        agent_name="ChildAgent",
        request_context=RuntimeContext(
            memory_enabled=True,
            agent_invocation_mode=AgentInvocationMode.DELEGATED,
            user_company="Contoso",
            user_timezone="America/New_York",
            user_name="Ada",
            user_email="ada@example.com",
        ),
    )

    assert values == {
        "agent_name": "ChildAgent",
        "tenant_name": None,
        "user_id": None,
        "client_timezone": None,
        "user_name": None,
        "user_email": None,
    }
    with pytest.raises(PromptBlockContractError, match=r"Missing prompt template variables: \['user_id'\]"):
        render_user_prompt_template("Owner: {{ user_id }}", values)


def test_user_template_caps_source_value_and_rendered_output() -> None:
    with pytest.raises(PromptBlockContractError, match="body exceeds 32768 characters"):
        validate_user_prompt_template("x" * 32_769)

    with pytest.raises(PromptBlockContractError, match="variable 'user_name' exceeds 4096 characters"):
        render_user_prompt_template("{{ user_name }}", {"user_name": "x" * 4_097})

    repeated = "{{ user_name }}" * 17
    with pytest.raises(PromptBlockContractError, match="Rendered prompt template exceeds 65536 characters"):
        render_user_prompt_template(repeated, {"user_name": "x" * 4_000})


def test_only_dynamic_db_override_bodies_are_rendered(monkeypatch: pytest.MonkeyPatch) -> None:
    import agentflow_core.prompts.user_templates as user_templates

    monkeypatch.setattr(
        user_templates,
        "prompt_template_values",
        lambda **_kwargs: {"user_name": "Ada"},
    )
    request_context = SimpleNamespace()

    rendered = render_prompt_block_templates(
        {
            "dynamic": prompt_block_row("dynamic", type="dynamic", body="Hello {{ user_name }}"),
            "static": prompt_block_row("static", body="Keep {{ user_name }} literal"),
            "managed": prompt_block_row("managed", type="dynamic"),
        },
        agent_name="Agent",
        request_context=request_context,
    )

    assert rendered["dynamic"].body == "Hello Ada"
    assert rendered["static"].body == "Keep {{ user_name }} literal"
    assert rendered["managed"].body is None


def test_render_runtime_prompt_block_bodies_renders_raw_templates_once_per_agent() -> None:
    from agentflow_core.prompts.user_templates import render_runtime_prompt_block_bodies

    request_context = RuntimeContext(
        memory_enabled=True,
        agent_invocation_mode=AgentInvocationMode.DIRECT,
        user_company="Contoso",
        user_timezone="UTC",
        user_name="{{ user_id }}",
        user_email="ada@example.com",
    )
    payloads = [
        prompt_block_row("greeting", type="dynamic", body="Hi {{ user_name }} from {{ agent_name }}"),
        prompt_block_row("already_rendered", type="dynamic", body="raw {{ user_email }}"),
        prompt_block_row("static_block", body="verbatim"),
    ]

    rendered = render_runtime_prompt_block_bodies(
        payloads,
        rendered_overrides={
            "already_rendered": prompt_block_row("already_rendered", type="dynamic", body="Rendered elsewhere")
        },
        agent_name="ResearchAgent",
        request_context=request_context,
    )

    # A value containing Jinja syntax stays literal — a single render never
    # re-substitutes user-controlled text — and agent_name is the consuming
    # agent's, not the root's.
    assert [block.body for block in rendered] == [
        "Hi {{ user_id }} from ResearchAgent",
        "Rendered elsewhere",
        "verbatim",
    ]
