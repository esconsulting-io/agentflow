"""Attachment and artifact workflows (Bugspray area ``files``) against the disposable stack.

Attachments are stored in the tenant's LocalStack bucket; artifacts are what the
scripted model emits (``fake_llm_scripts.py``) and the real artifact middleware
persists. See ``conftest.py`` for how to run.
"""

from __future__ import annotations

import base64
import json
import re
import uuid

import httpx
import pytest

from tests.stack_e2e.knowledge_helpers import regular_user, scripted_chat
from tests.stack_e2e.stack_client import MAIN_AGENT_ID, echo_token, root_text

pytestmark = [pytest.mark.stack, pytest.mark.live]

RESOURCE_AUTHOR_AGENT_ID = "3795144a-9d91-47b2-a5f0-928f82a9fd21"  # agents/resource_author_agent.py


# Every dev-bypass principal is a tenant admin (admins may read any attachment), so "another user" is the
# non-admin eval actor.
def other_user() -> dict[str, str]:
    return regular_user()


# 1x1 red PNG.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)


@pytest.fixture
def attachments(api: httpx.Client) -> list[str]:
    created: list[str] = []
    yield created
    for file_id in created:
        api.delete(f"/attachments/{file_id}")


def upload(api: httpx.Client, attachments: list[str], name: str, content: bytes, media_type: str) -> dict:
    response = api.post("/attachments", files={"file": (name, content, media_type)})
    assert response.status_code == 200, response.text
    body = response.json()
    attachments.append(body["file_id"])
    return body


# --------------------------------------------------------------------------- WF:files/upload-attachment
def test_attachment_upload_read_download_isolation_and_delete(api: httpx.Client, attachments: list[str]) -> None:
    """Fails if limits aren't published, the file doesn't round-trip, another user can reach it, or delete leaks."""
    policy = api.get("/attachments/policy")
    assert policy.status_code == 200, policy.text
    limits = policy.json()
    assert limits["max_file_size_bytes"] > 0 and limits["max_file_count"] > 0, limits

    content = b"Harbour pilot log\n\nThe pilot boards inbound tankers at the outer buoy before the tide turns.\n"
    uploaded = upload(api, attachments, "pilot-log.txt", content, "text/plain")
    file_id = uploaded["file_id"]
    assert uploaded["original_name"] == "pilot-log.txt" and uploaded["file_size"] == len(content), uploaded
    assert uploaded["processing_status"] == "ready", uploaded

    excerpt = api.get(f"/attachments/{file_id}/excerpt")
    assert excerpt.status_code == 200, excerpt.text
    assert "outer buoy" in excerpt.json()["excerpt"], excerpt.json()
    download = api.get(f"/attachments/{file_id}/download")
    assert download.status_code == 200 and download.content == content, download.status_code
    listed = api.get("/attachments")
    assert listed.status_code == 200, listed.text
    assert file_id in listed.text

    for path in (f"/attachments/{file_id}", f"/attachments/{file_id}/excerpt", f"/attachments/{file_id}/download"):
        response = api.get(path, headers=other_user())
        assert response.status_code == 404, (path, response.status_code, response.text)
    assert api.delete(f"/attachments/{file_id}", headers=other_user()).status_code == 404
    assert file_id not in api.get("/attachments", headers=other_user()).text

    deleted = api.delete(f"/attachments/{file_id}")
    assert deleted.status_code == 200, deleted.text
    attachments.remove(file_id)
    assert api.get(f"/attachments/{file_id}").status_code == 404
    assert api.get(f"/attachments/{file_id}/download").status_code == 404


def test_attachment_over_the_size_limit_is_refused(api: httpx.Client) -> None:
    """Fails if an upload above the published per-file limit is stored."""
    limit = api.get("/attachments/policy").json()["max_file_size_bytes"]
    before = api.get("/attachments").text
    response = api.post("/attachments", files={"file": ("too-big.txt", b"a" * (limit + 1), "text/plain")})
    assert response.status_code == 400 and "File too large" in response.text, (response.status_code, response.text)
    assert api.get("/attachments").text == before


# --------------------------------------------------------------------------- WF:files/chat-with-attachment
def test_chat_answer_reflects_attached_document(
    api: httpx.Client, provider: httpx.Client, attachments: list[str], conversations: list[str]
) -> None:
    """Fails if an attached document's text doesn't reach the model or its answer doesn't come back."""
    token = echo_token()
    doc = upload(
        api,
        attachments,
        "briefing.md",
        f"# Briefing\n\nThe answer code is STACK_E2E_ECHO {token}\n".encode(),
        "text/markdown",
    )
    conversation_id, events = _chat(api, "Read the briefing.", attachment_ids=[doc["file_id"]])
    conversations.append(conversation_id)
    _, result = root_text(events)
    assert f"STACK_E2E_REPLY {token}" in result, result
    # The token is only in the document, so the provider answering it proves the document reached the model.
    # (Its logged text is the prompt's tail, which now ends in system reminders, so match the answer.)
    seen = provider.get("/__e2e/requests").json()["requests"]
    assert any(entry["answer"] == f"STACK_E2E_REPLY {token}" for entry in seen), seen[-3:]


def test_image_attachment_moves_a_text_only_model_to_a_vision_model(
    api: httpx.Client, provider: httpx.Client, attachments: list[str], conversations: list[str]
) -> None:
    """Fails if an image is sent to a text-only model instead of switching to the default vision model."""
    image = upload(api, attachments, "chart.png", PNG, "image/png")
    token = echo_token()
    conversation_id, events = _chat(
        api,
        f"STACK_E2E_ECHO {token} describe the chart",
        attachment_ids=[image["file_id"]],
        model="openrouter/meta-llama/llama-3.3-70b-instruct",  # text-only, and no OpenRouter key on this stack
    )
    conversations.append(conversation_id)
    _, result = root_text(events)
    assert f"STACK_E2E_REPLY {token}" in result, result
    entry = next(
        entry
        for entry in provider.get("/__e2e/requests").json()["requests"]
        # The agent turn, not the title helper (chat.completions) that also echoes the token.
        if entry["answer"] == f"STACK_E2E_REPLY {token}" and entry["api"] in {"responses", "messages"}
    )
    vision_model = api.get(f"/agents/{MAIN_AGENT_ID}").json()["resolved_llm_config"]["model"]
    assert entry["model"] == vision_model.split("/", 1)[1], entry
    assert entry.get("images", 0) >= 1, "the image never reached the vision model as an image part"


def test_large_attachment_is_truncated_inline_and_paged_with_read_attachment(
    api: httpx.Client, provider: httpx.Client, attachments: list[str], conversations: list[str]
) -> None:
    """Fails if a large file is inlined whole or read_attachment's paging skips, repeats or never reaches its end."""
    tail_marker = f"TAILSECTION{uuid.uuid4().hex[:8]}"
    lines = [f"Section {index:05d}: routine inspection notes for pump {index:05d} were filed." for index in range(4000)]
    lines.append(f"Final section: the decisive reading is {tail_marker}.")
    doc = upload(api, attachments, "inspections.txt", "\n".join(lines).encode(), "text/plain")
    assert doc["content_preview_truncated"] is True, doc

    # Each page is read in a fresh conversation: ten echoed pages in one history would trigger context compaction,
    # which this test isn't about (and the scripted provider doesn't serve /v1/responses/compact).
    def read(start_line: int) -> str:
        conversation, events = scripted_chat(
            api,
            provider,
            MAIN_AGENT_ID,
            "Keep reading the inspections file.",
            [
                {"tool": "read_attachment", "arguments": {"file_id": doc["file_id"], "start_line": start_line}},
                {"text": "PAGE {tool_output}"},
            ],
            attachment_ids=[doc["file_id"]],
        )
        conversations.append(conversation)
        return root_text(events)[1]

    page = read(1)
    assert "Section 00000" in page and tail_marker not in page, page[-500:]
    sections: list[int] = []
    for _ in range(len(lines)):
        # The page reaches the model JSON-encoded, so match tokens rather than lines.
        sections += [int(number) for number in re.findall(r"Section (\d{5}):", page)]
        # Each page header says "**Next:** start_line=K" while more remains (framework/tools/line_pages.py).
        next_page = re.search(r"\*\*Next:\*\* start_line=(\d+)", page)
        if next_page is None:
            break
        page = read(int(next_page.group(1)))
    assert next_page is None and tail_marker in page, page[-500:]
    # Pages are contiguous: every section exactly once, in order.
    assert sections == list(range(4000)), [n for a, n in zip(sections, sections[1:], strict=False) if n != a + 1][:5]


def _chat(api: httpx.Client, message: str, **body) -> tuple[str, list[dict]]:
    response = api.post(
        f"/agents/{MAIN_AGENT_ID}/chat",
        json={
            "message": message,
            "message_id": f"up_{uuid.uuid4().hex}",
            "stream": True,
            "selected_tools": [],
            **body,
        },
    )
    assert response.status_code == 200, response.text
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    assert not [event for event in events if event["type"] == "error"], events
    return next(event for event in events if event["type"] == "stream_accepted")["content"]["conversation_id"], events


# --------------------------------------------------------------------------- WF:files/artifact-generation
REPORT_MARKDOWN = "## Findings\n\nTide gauges drifted 4 cm after the storm.\n\n- Recalibrate gauge 7\n"


def _generate_report(api: httpx.Client, provider: httpx.Client, title: str) -> tuple[str, list[dict]]:
    report = json.dumps({"title": title, "content": REPORT_MARKDOWN, "version": 1})
    return scripted_chat(
        api,
        provider,
        MAIN_AGENT_ID,
        "Write a tide gauge report.",
        [{"text": f"Here is the report.\n<report>{report}</report>\nDone."}],
    )


def test_agent_generated_report_is_persisted_and_listed(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a streamed report artifact isn't announced, persisted, or listed for its conversation."""
    title = f"Tide gauge report {uuid.uuid4().hex[:6]}"
    conversation_id, events = _generate_report(api, provider, title)
    conversations.append(conversation_id)
    deltas, result = root_text(events)
    assert "<report>" not in deltas, "raw artifact XML leaked into the stream"
    assert "artifact-marker" in deltas and 'type="report"' in deltas, deltas

    listed = api.get(f"/conversations/{conversation_id}/artifacts")
    assert listed.status_code == 200, listed.text
    reports = [artifact for artifact in listed.json() if artifact["artifact_type"] == "report"]
    assert len(reports) == 1, listed.json()
    assert f'id="{reports[0]["id"]}"' in deltas
    artifact = api.get(f"/artifacts/{reports[0]['id']}")
    assert artifact.status_code == 200, artifact.text
    assert artifact.json()["content"]["title"] == title
    assert artifact.json()["content"]["content"].strip() == REPORT_MARKDOWN.strip()
    assert api.get(f"/conversations/{conversation_id}/artifacts", headers=other_user()).status_code in (403, 404)


# --------------------------------------------------------------------------- WF:files/edit-artifact
def test_edit_report_with_version_checks_state_action_and_download(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a stale edit wins, state accepts server keys, an undeclared action runs, or download breaks."""
    conversation_id, _ = _generate_report(api, provider, "Editable tide report")
    conversations.append(conversation_id)
    artifact_id = api.get(f"/conversations/{conversation_id}/artifacts").json()[0]["id"]

    edited = {"title": "Edited tide report", "content": REPORT_MARKDOWN + "\nEdited by a reviewer.\n", "version": 2}
    response = api.patch(f"/artifacts/{artifact_id}/content", json={"content": edited, "expectedVersion": 1})
    assert response.status_code == 200, response.text
    assert response.json()["content"]["title"] == "Edited tide report"
    stale = api.patch(
        f"/artifacts/{artifact_id}/content",
        json={"content": {**edited, "title": "Lost update", "version": 3}, "expectedVersion": 1},
    )
    assert stale.status_code == 409, stale.text
    assert api.get(f"/artifacts/{artifact_id}").json()["content"]["title"] == "Edited tide report"

    viewed = api.patch(f"/artifacts/{artifact_id}/state", json={"state": {"viewed": True}})
    assert viewed.status_code == 200, viewed.text
    assert viewed.json()["state"].get("viewed") is True, viewed.json()
    forged = api.patch(f"/artifacts/{artifact_id}/state", json={"state": {"stream_status": "failed"}})
    assert forged.status_code == 400 and "stream_status" in forged.text, forged.text
    oversized = api.patch(f"/artifacts/{artifact_id}/state", json={"state": {"note": "x" * 20_000}})
    assert oversized.status_code == 413, oversized.text
    assert api.get(f"/artifacts/{artifact_id}").json()["state"] == {"viewed": True, "stream_status": "complete"}

    # Reports declare only state actions; /action is for event actions, which no bundled artifact type declares.
    action = api.post(
        f"/artifacts/{artifact_id}/action",
        json={"actionName": "viewed", "eventId": uuid.uuid4().hex, "summary": {"by": "stack-e2e"}},
    )
    assert action.status_code == 400, action.text
    assert "Declared event actions" in action.text

    download = api.get(f"/artifacts/{artifact_id}/download", params={"format": "docx"})
    assert download.status_code == 200, download.text
    assert download.content[:2] == b"PK" and "Edited tide report.docx" in download.headers["content-disposition"]


# --------------------------------------------------------------------------- WF:files/custom-artifact-types
MDX = (
    # Values come from the payload (example_data); @data constants may not shadow payload keys.
    "@surface gauge-card catalog=basic\n\n"
    "@root\n"
    '<Column id="root">\n'
    '  <Text id="gauge">{{/gauge}}</Text>\n'
    '  <Text id="drift">{{/drift}}</Text>\n'
    "</Column>"
)


def test_custom_artifact_type_create_draft_availability_assignment_archive(
    api: httpx.Client, provider: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a type can't be created directly or from a draft, availability/archive don't change visibility,
    a regular user may create one, or assignment doesn't reach the agent."""
    catalog = api.get("/artifact-types")
    assert catalog.status_code == 200, catalog.text
    assert "report" in catalog.text

    name = f"stack_e2e_{uuid.uuid4().hex[:8]}"
    definition = {"name": name, "description": "A tide gauge card.", "label": "Gauge card", "body": "Emit a card."}
    assert api.post("/artifact-types", json=definition, headers=regular_user()).status_code == 403
    created = api.post("/artifact-types", json=definition)
    assert created.status_code == 201, created.text
    artifact_id = created.json()["id"]

    def listed(headers: dict[str, str] | None = None, **params: bool) -> dict[str, dict]:
        response = api.get("/artifact-types", headers=headers, params=params)
        assert response.status_code == 200, response.text
        return {item["name"]: item for item in _items(response.json())}

    assert name in listed()
    hidden = api.patch(f"/artifact-types/{artifact_id}", json={"available": False})
    assert hidden.status_code == 200, hidden.text
    assert name not in listed(regular_user())
    shown = api.patch(f"/artifact-types/{artifact_id}", json={"available": True})
    assert shown.status_code == 200, shown.text
    assert name in listed(regular_user())

    assigned = api.put(f"/agents/{MAIN_AGENT_ID}/artifact-types/{artifact_id}")
    assert assigned.status_code == 200, assigned.text
    assert name in [row["name"] for row in api.get(f"/agents/{MAIN_AGENT_ID}/artifact-types").json()]
    unassigned = api.delete(f"/agents/{MAIN_AGENT_ID}/artifact-types/{artifact_id}")
    assert unassigned.status_code == 204, unassigned.text

    # Deleting archives the type: gone from the catalog, still listed as archived so saved artifacts render.
    archived = api.delete(f"/artifact-types/{artifact_id}")
    assert archived.status_code == 204, archived.text
    assert name not in listed()
    assert listed(include_archived=True)[name]["archived"] is True
    assert api.get(f"/artifact-types/{artifact_id}").status_code == 404

    draft = json.dumps({"mdx": {"catalog_id": "basic", "source": MDX}, "example_data": {"gauge": "7", "drift": "4 cm"}})
    conversation_id, events = scripted_chat(
        api,
        provider,
        RESOURCE_AUTHOR_AGENT_ID,
        "Design a gauge card.",
        [{"text": f"<draft_artifact_renderer>{draft}</draft_artifact_renderer>"}],
        origin_metadata={
            "surface": "artifacts_settings",
            "custom_artifact_authoring": {"label": "Gauge card", "description": "Shows one tide gauge."},
        },
    )
    conversations.append(conversation_id)
    drafts = [
        artifact
        for artifact in api.get(f"/conversations/{conversation_id}/artifacts").json()
        if artifact["artifact_type"] == "draft_artifact_renderer"
    ]
    assert len(drafts) == 1, (root_text(events)[0], drafts)
    saved = api.post("/artifact-types/from-draft", json={"draft_id": drafts[0]["id"]})
    assert saved.status_code == 201, saved.text
    saved_name = saved.json()["name"]
    assert saved_name in listed()
    assert api.delete(f"/artifact-types/{saved.json()['id']}").status_code == 204
    assert api.get(f"/artifacts/{drafts[0]['id']}").json()["state"].get("saved") is True


def _items(payload: object) -> list[dict]:
    if isinstance(payload, dict):
        for key in ("artifact_types", "items", "artifacts"):
            if isinstance(payload.get(key), list):
                return payload[key]
    assert isinstance(payload, list), payload
    return payload
