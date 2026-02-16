"""
AgentFlow SDK - Attachments and Vision

Demonstrates:
- Upload attachment via POST /agents/{agent_id}/attachments
- List attachments via GET /agents/{agent_id}/attachments
- Chat with attachment_ids via POST /agent/{agent_id}/chat
- Optional image upload via ATTACHMENT_IMAGE_PATH
"""

import asyncio
import os
import tempfile
import uuid
from pathlib import Path

import httpx


async def main():
    base_url = os.getenv("AGENTFLOW_ENDPOINT", "http://localhost:8000")
    token = os.getenv("AGENTFLOW_TOKEN")
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=120.0)

    async def api_get(path: str, *, params: dict | None = None):
        r = await client.get(path, params=params)
        r.raise_for_status()
        return r.json()

    async def api_post(path: str, payload: dict | None = None):
        r = await client.post(path, json=payload)
        r.raise_for_status()
        return r.json()

    async def api_delete(path: str):
        r = await client.delete(path)
        r.raise_for_status()
        return r.json()

    def _extract_content(events: list[dict]) -> str:
        return "".join(
            e.get("content", "")
            for e in events
            if e.get("type") == "content" and isinstance(e.get("content"), str)
        )

    agents = await api_get("/agents")
    parent = next((a for a in agents if a.get("name") == "MainAgent"), None) or next(
        (a for a in agents if a.get("id")), None
    )
    if not parent:
        raise RuntimeError("No agents found. Is the server seeded/started?")

    run_id = uuid.uuid4().hex[:8]
    created = await api_post(
        f"/agent/{parent['id']}/subagents",
        {
            "name": f"AttachmentDemoAgent-{run_id}",
            "description": "Demo agent for attachments and vision",
            "system_prompt": "You summarize attached files and images.",
        },
    )
    agent_id = created["id"]
    conversation_id = str(uuid.uuid4())
    print(f"Created agent: {agent_id}")

    file_ids: list[str] = []

    temp_text = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
    temp_text.write(
        "Project Summary\n"
        "- Goal: Improve onboarding completion.\n"
        "- KPI: Increase activation by 12 percent.\n"
        "- Risks: unclear setup instructions.\n"
    )
    temp_text.flush()
    temp_text.close()
    text_path = Path(temp_text.name)

    try:
        with text_path.open("rb") as f:
            upload = await client.post(
                f"/agents/{agent_id}/attachments",
                data={"conversation_id": conversation_id},
                files={"file": (text_path.name, f, "text/plain")},
            )
        upload.raise_for_status()
        text_attachment = upload.json()
        file_ids.append(text_attachment["file_id"])
        print(f"Uploaded text attachment: {text_attachment['file_id']}")

        image_path_raw = os.getenv("ATTACHMENT_IMAGE_PATH")
        if image_path_raw:
            image_path = Path(image_path_raw).expanduser()
            if image_path.exists():
                content_type = "image/png" if image_path.suffix.lower() == ".png" else "image/jpeg"
                with image_path.open("rb") as f:
                    image_upload = await client.post(
                        f"/agents/{agent_id}/attachments",
                        data={"conversation_id": conversation_id},
                        files={"file": (image_path.name, f, content_type)},
                    )
                image_upload.raise_for_status()
                image_attachment = image_upload.json()
                file_ids.append(image_attachment["file_id"])
                print(f"Uploaded image attachment: {image_attachment['file_id']}")
            else:
                print(f"ATTACHMENT_IMAGE_PATH not found: {image_path}")

        listing = await api_get(
            f"/agents/{agent_id}/attachments",
            params={"conversation_id": conversation_id, "limit": 20},
        )
        print(f"Listed attachments: {listing.get('total_count')}")

        result = await api_post(
            f"/agent/{agent_id}/chat",
            {
                "message": "Summarize key points from the attached content in 3 bullets.",
                "conversation_id": conversation_id,
                "message_id": str(uuid.uuid4()),
                "attachment_ids": file_ids,
                "image_detail": "high",
                "stream": False,
            },
        )
        print(f"Attachment-aware response: {_extract_content(result.get('events', []))[:220]}...")
    except httpx.HTTPStatusError as exc:
        print(f"Attachment flow unavailable in this environment: {exc.response.text}")
    finally:
        for file_id in file_ids:
            try:
                await api_delete(f"/agents/{agent_id}/attachments/{file_id}")
            except Exception:
                pass
        try:
            await api_delete(f"/agent/{agent_id}")
        finally:
            if text_path.exists():
                text_path.unlink()

    print("Cleanup complete")
    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())

