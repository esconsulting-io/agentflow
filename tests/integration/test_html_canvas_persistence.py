"""Persistence contract for ``html_canvas`` and ``motion_html_canvas`` artifacts.

The model authors both canvas types inline; every authoring path saves through ``ArtifactService``, which validates
the document. The full static/motion security corpus belongs to the pure validator tests. These database cases
retain a representative parser differential at the persistence seam and prove rich canvases reach storage as the
validator's canonical serialization, including the renderer's real-head CSP anchor.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
from typing import Any
import uuid

import pytest
import pytest_asyncio

from framework import conversation_part_store
from framework.agents.response_write_fences import bind_response_root, standalone_conversation_writer
from framework.artifacts.artifact_service import ArtifactService
from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.html_safety import (
    HTML_SANDBOX_CONTRACT,
    MAX_HTML_ATTRIBUTES,
    MAX_HTML_BYTES,
    MAX_HTML_DEPTH,
    MAX_MOTION_DURATION_SECONDS,
    MOTION_HTML_CONTRACT,
    validate_html_canvas_document,
)
from framework.artifacts.specs import ArtifactContentValidationError
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.chat_runs.agent_chat_runtime import settle_conversation_run
from framework.context.tool_context import clear_context
from framework.conversation_management.conversation_service import ConversationService
from framework.conversation_part_store import ConversationPartStore
from framework.database.base import ConversationPartData
from framework.database.connection import _tenant_database_registry, get_database, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.utils.async_tasks import drain_background_tasks
from framework.utils.datetime_utils import utc_now_aware
from tests.fixtures.html_canvas_security import _REJECTED, _motion, _probe
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]

_TENANT_PREFIX = "processing-test-html-canvas-"
_OWNER = canonical_test_user_id("html-canvas-owner")
_TEXTURE = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='8' height='8'%3E"
    "%3Ccircle cx='4' cy='4' r='1' fill='%23cbd5e1'/%3E%3C/svg%3E"
)
_PNG = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5E"
    "rkJggg=="
)
_RICH_STATIC = """<!-- palette notes: <head> anchors the renderer CSP -->
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Inter:wght@400;700&display=swap">
  <style>
    :root { --ink: #102a43; --accent: #0f766e; }
    body { margin: 0; font-family: Inter, Arial, sans-serif; color: var(--ink);
      background: linear-gradient(135deg, #f0fdfa 0%, #fef3c7 100%); }
    .texture { background-image: url("__TEXTURE__"); }
    .badge::before { content: "\\2014  "; }
    .bar { fill: url(#bar-fill); }
    @media (prefers-reduced-motion: reduce) { * { animation: none !important; } }
  </style>
</head>
<body>
  <header class="texture"><h1>Renewal Snapshot &amp; Outlook</h1></header>
  <img alt="logo" width="24" height="24" src="__PNG__">
  <svg viewBox="0 0 200 100" role="img" aria-label="Quarterly revenue" xmlns:xlink="http://www.w3.org/1999/xlink">
    <defs>
      <linearGradient id="bar-fill" x1="0" x2="0" y1="0" y2="1">
        <stop offset="0" stop-color="#14b8a6"/><stop offset="1" stop-color="#0f766e"/>
      </linearGradient>
    </defs>
    <rect class="bar" x="10" y="40" width="30" height="60">
      <animate attributeName="height" values="0;60" dur="1s"/>
    </rect>
    <rect x="50" y="20" width="30" height="80" fill="url(#bar-fill)"/>
    <use href="#bar-fill"/>
    <image xlink:href="data:image/png;base64,iVBORw0KGgo=" width="8" height="8"/>
    <text x="10" y="95">Q1 &lt; Q2</text>
  </svg>
  <table><tr><th>Region</th><td>EMEA</td></tr></table>
  <a href="#top">Back to top</a>
</body>
</html>""".replace("__TEXTURE__", _TEXTURE).replace("__PNG__", _PNG)

_RICH_MOTION = """<!doctype html>
<html>
<head>
  <style>
    [data-motion-canvas] { position: relative; aspect-ratio: 16 / 9;
      background: radial-gradient(circle at 20% 20%, #1e293b, #020617); color: #f8fafc; }
    .motion-frame { position: absolute; inset: 0; opacity: 0; }
    .motion-frame[data-active="true"] { opacity: 1; }
    .motion-frame[data-active="true"] .reveal { animation: lift-in 600ms ease both; }
    .route { fill: none; stroke: currentColor; stroke-dasharray: 720; stroke-dashoffset: 720; }
    .motion-frame[data-active="true"] .route { animation: draw-route 1800ms ease-out both; }
    @keyframes lift-in { from { opacity: 0; transform: translateY(16px); } to { opacity: 1; transform: none; } }
    @keyframes draw-route { to { stroke-dashoffset: 0; } }
    @media (prefers-reduced-motion: reduce) { .reveal, .route { animation: none; } }
  </style>
</head>
<body>
  <main data-motion-canvas data-aspect-ratio="16:9">
    <section class="motion-frame" data-duration="4"><h1 class="reveal">Pipeline grew 38%</h1></section>
    <section class="motion-frame" data-duration="5.5">
      <svg viewBox="0 0 640 280" role="img" aria-label="Expansion path">
        <path class="route" d="M60 220 C180 80 320 250 460 90 S580 120 600 60"/>
        <circle cx="60" cy="220" r="8">
          <animate attributeName="r" values="6;10;6" dur="2s" repeatCount="indefinite"/>
        </circle>
      </svg>
    </section>
  </main>
</body>
</html>"""


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def canvas_tenant() -> AsyncIterator[str]:
    """Provision, migrate, and bootstrap one disposable tenant database."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("html canvas integration tests require DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    name = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    created = False
    try:
        await clone_migrated_tenant(name)
        created = True
        async with tenant_context(name):
            await bootstrap_tenant(await get_database())
        yield name
    finally:
        if created:
            entry = _tenant_database_registry.detach_for_testing(name)
            if entry is not None:
                await entry.close()
            await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


@pytest_asyncio.fixture(loop_scope="module")
async def canvas_conversation(canvas_tenant: str) -> AsyncIterator[tuple[str, str]]:
    """A real owned conversation; its attribution part is written by the actual consuming root."""
    async with tenant_context(canvas_tenant):
        agent = await AgentDefinitionStore(await get_database()).get_agent_by_name("MainAgent")
        assert agent is not None
        conv = await ConversationService.create_conversation(
            title="html canvas integration", owner_user_id=_OWNER, agent_id=agent.id
        )
        message_id = RealTestDataFactory.create_unique_id("msg")
    try:
        yield conv.id, message_id
    finally:
        async with tenant_context(canvas_tenant):
            await ConversationService.delete_conversation(conv.id)


@asynccontextmanager
async def _canvas_writer(canvas_tenant: str, canvas_conversation: tuple[str, str]):
    conversation_id, message_id = canvas_conversation
    async with tenant_context(canvas_tenant):
        saved = await ConversationService.get_conversation(conversation_id)
        assert saved is not None and saved.agent_id is not None
        set_full_context_fixture(None, canvas_tenant, _OWNER, agent_id=saved.agent_id)
        root_call_id = RealTestDataFactory.create_unique_id("root")
        try:
            async with standalone_conversation_writer(
                conversation_id=conversation_id,
                call_id=root_call_id,
                parent_call_id=None,
                user_id=_OWNER,
                message_id=None,
                agent_id=saved.agent_id,
            ) as run:
                assert run is not None
                with bind_response_root(root_call_id):
                    await ConversationPartStore(await get_database()).create_conversation_part(
                        ConversationPartData(
                            id=message_id,
                            conversation_id=conversation_id,
                            part_type="agent_text",
                            seq=await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, 1),
                            call_id=root_call_id,
                            parent_call_id=root_call_id,
                            root_call_id=root_call_id,
                            content="designing a canvas",
                            started_at=utc_now_aware(),
                        )
                    )
                    yield root_call_id, saved.agent_id
                    await drain_background_tasks()
                    assert await settle_conversation_run(run_id=run.id, status="completed") is None
        finally:
            clear_context()


async def _save(
    canvas_tenant: str, canvas_conversation: tuple[str, str], artifact_type: str, content: dict[str, Any]
) -> Any:
    conversation_id, message_id = canvas_conversation
    async with _canvas_writer(canvas_tenant, canvas_conversation):
        return await ArtifactService.create_artifact(
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=content,
            created_by_part_id=message_id,
        )


def _content(artifact_type: str, html: str) -> dict[str, Any]:
    if artifact_type == "motion_html_canvas":
        return {"title": "Q3", "html": html, "duration_seconds": 1, "frame_count": 1}
    return {"title": "Q3", "html": html}


async def _artifacts(canvas_tenant: str, conversation_id: str) -> list[Any]:
    async with tenant_context(canvas_tenant):
        return await ArtifactService.get_artifacts_by_conversation(conversation_id)


def _assert_csp_anchor_is_real_head(stored_html: str) -> None:
    """The SPA injects its CSP after the first ``<head...>`` match; that match must open the document head."""
    match = re.search(r"<head[^>]*>", stored_html, re.IGNORECASE)
    assert match is not None
    assert re.fullmatch(r"<!DOCTYPE html><html(?: [^<>]*)?>", stored_html[: match.start()])
    assert match.group(0) == "<head>"


@pytest.mark.parametrize("artifact_type", ["html_canvas", "motion_html_canvas"])
@pytest.mark.parametrize("probe", ["noscript_parser_differential"])
async def test_unsafe_canvas_is_rejected_without_an_artifact_row(
    canvas_tenant: str, canvas_conversation: tuple[str, str], artifact_type: str, probe: str
) -> None:
    """Fails when a sandbox-bypass payload is stored or its violation is not reported at the html field."""
    html, violation = _REJECTED[probe]
    supplied = _motion(html) if artifact_type == "motion_html_canvas" else html

    conversation_id, message_id = canvas_conversation
    async with _canvas_writer(canvas_tenant, canvas_conversation):
        with pytest.raises(ArtifactContentValidationError) as rejected:
            await ArtifactService.create_artifact(
                conversation_id=conversation_id,
                artifact_type=artifact_type,
                content=_content(artifact_type, supplied),
                created_by_part_id=message_id,
            )

    assert [(error["loc"], error["msg"]) for error in rejected.value.errors] == [(("html",), violation)]
    assert await _artifacts(canvas_tenant, canvas_conversation[0]) == []


@pytest.mark.parametrize(
    ("artifact_type", "html", "expected_markers"),
    [
        (
            "html_canvas",
            _RICH_STATIC,
            [
                "linear-gradient(135deg",
                'url("data:image/svg+xml,',
                'src="data:image/png;base64,',
                '<linearGradient id="bar-fill"',
                'fill="url(#bar-fill)"',
                '<animate attributeName="height" values="0;60" dur="1s" />',
                '<image xlink:href="data:image/png;base64,iVBORw0KGgo="',
                "Q1 &lt; Q2",
                'href="https://fonts.googleapis.com/css2?family=Inter:wght@400;700&amp;display=swap"',
            ],
        ),
        (
            "motion_html_canvas",
            _RICH_MOTION,
            ["radial-gradient(", "@keyframes draw-route", 'class="motion-frame" data-duration="5.5"', "repeatCount"],
        ),
        (
            "html_canvas",
            _probe("<pre>" + "&" * 100_000 + "</pre>"),
            ["<pre>", "&amp;" * 100_000],
        ),
    ],
)
async def test_rich_canvas_is_stored_as_canonical_html(
    canvas_tenant: str, canvas_conversation: tuple[str, str], artifact_type: str, html: str, expected_markers: list[str]
) -> None:
    """Fails when legitimate gradients, data: images, SVG charts or CSS animation are rejected or stored raw, or
    when a motion canvas keeps authored timing that disagrees with its frames."""
    artifact = await _save(canvas_tenant, canvas_conversation, artifact_type, _content(artifact_type, html))

    stored = artifact.content["html"]
    assert stored == validate_html_canvas_document(html, require_motion=artifact_type == "motion_html_canvas").html
    assert validate_html_canvas_document(stored).html == stored
    assert "<!--" not in stored
    _assert_csp_anchor_is_real_head(stored)
    for marker in expected_markers:
        assert marker in stored
    if artifact_type == "motion_html_canvas":
        assert (artifact.content["frame_count"], artifact.content["duration_seconds"]) == (2, 9.5)


async def test_header_without_head_is_stored_with_a_real_head_first(
    canvas_tenant: str, canvas_conversation: tuple[str, str]
) -> None:
    """Fails when a document whose first ``<head`` match is ``<header>`` is stored without a leading real head."""
    html = "<!doctype html><html><body><header>Account plan</header><p>Ready.</p></body></html>"

    artifact = await _save(canvas_tenant, canvas_conversation, "html_canvas", _content("html_canvas", html))

    assert artifact.content["html"] == (
        "<!DOCTYPE html><html><head></head><body><header>Account plan</header><p>Ready.</p></body></html>"
    )


async def test_canvas_contract_text_comes_only_from_the_validator() -> None:
    """Fails when a canvas spec drops the validator's contract or a canvas skill restates its limits."""
    assert HTML_SANDBOX_CONTRACT in get_artifact_default("html_canvas").body
    motion_spec = get_artifact_default("motion_html_canvas").body
    assert HTML_SANDBOX_CONTRACT in motion_spec
    assert MOTION_HTML_CONTRACT in motion_spec

    limits = {
        str(MAX_HTML_BYTES // 1024),
        str(MAX_HTML_DEPTH),
        str(MAX_HTML_ATTRIBUTES),
        str(MAX_MOTION_DURATION_SECONDS),
    }
    skills_root = Path(__file__).resolve().parents[2] / "skills"
    for skill_file in (
        skills_root / "html-canvas" / "SKILL.md",
        skills_root / "motion-html-canvas" / "SKILL.md",
        skills_root / "motion-html-canvas" / "frame-contract.md",
    ):
        restated = {limit for limit in limits if re.search(rf"\b{limit}\b", skill_file.read_text(encoding="utf-8"))}
        assert restated == set(), f"{skill_file.name} restates sandbox limits {sorted(restated)}"
