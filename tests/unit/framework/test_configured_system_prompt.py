"""Regression tests for configured prompt selection and tenant overrides."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from agentflow_core.agents._prompt_mixin import PromptMixin
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.models.system_prompt_provenance import prompt_sha256
from agentflow_core.prompts import PromptBuilder
from agentflow_core.prompts.block_registry import prompt_block_registry, static_block
from agentflow_core.utils.prompt_errors import PromptBlockContractError
from tests.fixtures.prompt_blocks import prompt_block_row


class _MixinHost(PromptMixin):
    """Minimal stub that surfaces ``_build_static_system_prompt`` without
    pulling in the full ``Agent`` constructor."""

    def __init__(self, name: str = "TestAgent"):
        self.name = name
        self.role = ExecutionType.AGENT
        self.config = SimpleNamespace()
        self._db_agent_id = None
        self._include_datetime: bool | None = None


_CODE_BLOCKS = (("soul", 10), ("role", 20), ("communication", 30), ("constitution", 40))


def _rendered(**bodies: str) -> str:
    """The static prompt ``PromptBuilder`` renders for these blocks, in registry order."""
    return "\n\n".join(f"<{name}>\n{body}\n</{name}>" for name, body in bodies.items())


@pytest.fixture(autouse=True)
def _code_prompt_blocks(isolated_prompt_block_registry: None) -> None:
    """Every agent's defaults are exactly these four code blocks, rendered in this order."""
    prompt_block_registry.restore({})
    for name, order in _CODE_BLOCKS:
        static_block(name, f"Code {name}.", order=order)


def _config(block_ids: list[str], **extra: Any) -> dict[str, Any]:
    return {"block_ids": block_ids, **extra}


def test_returns_none_when_block_ids_missing_or_malformed():
    host = _MixinHost()
    with pytest.raises(PromptBlockContractError, match="block_ids"):
        host._build_static_system_prompt({})
    with pytest.raises(PromptBlockContractError, match="block_ids"):
        host._build_static_system_prompt({"block_ids": "not-a-list"})


def test_empty_block_ids_is_authoritative():
    host = _MixinHost()
    rendered = host._build_static_system_prompt({"block_ids": []})

    # No code default fills in an explicitly empty selection.
    assert rendered == ""


def test_configured_system_prompt_rejects_disabled_static_override():
    host = _MixinHost(name="MainAgent")

    with pytest.raises(PromptBlockContractError):
        host._build_static_system_prompt(
            _config(["soul", "role", "constitution"]),
            prompt_block_overrides={"role": prompt_block_row("role", body="Tenant role", available=False)},
        )


def test_default_system_prompt_uses_static_content_override():
    host = _MixinHost()

    rendered = host._build_static_system_prompt(
        None,
        prompt_block_overrides={
            "communication": prompt_block_row("communication", body="Tenant communication override.")
        },
    )

    assert rendered == _rendered(
        soul="Code soul.",
        role="Code role.",
        communication="Tenant communication override.",
        constitution="Code constitution.",
    )


def test_frozen_prompt_component_receipt_uses_the_selected_revision_and_exact_rendered_bytes():
    host = _MixinHost()
    components = []
    row = prompt_block_row("role", body="  Tenant role.\nSecond line.  ", revision=17)
    rendered = host._build_static_system_prompt(
        _config(["role"]), prompt_block_overrides={"role": row}, provenance_components=components
    )
    assert rendered == "<role>\nTenant role.\nSecond line.\n</role>"
    assert [component.model_dump() for component in components] == [
        {
            "name": "role",
            "layer": "tenant",
            "revision": 17,
            "sha256": prompt_sha256(rendered),
            "source_id": row.id,
            "owner_agent_id": row.owner_agent_id,
            "owner_scope": row.owner_scope,
        }
    ]


def test_default_system_prompt_filters_disabled_static_override():
    host = _MixinHost()

    rendered = host._build_static_system_prompt(
        None,
        prompt_block_overrides={"role": prompt_block_row("role", body="Tenant role override.", available=False)},
    )

    # The disabled block leaves the defaults; neither its tenant body nor its code body renders.
    assert rendered == _rendered(
        soul="Code soul.", communication="Code communication.", constitution="Code constitution."
    )


def test_default_tenant_override_failure_cannot_fall_back_to_framework_prompt():
    host = _MixinHost()
    with (
        patch.object(PromptBuilder, "build", side_effect=ValueError("Invalid tenant override")),
        pytest.raises(PromptBlockContractError, match="Failed to build static system prompt"),
    ):
        host._build_static_system_prompt(
            None,
            prompt_block_overrides={
                "communication": prompt_block_row("communication", body="Tenant-owned communication rules.")
            },
        )
