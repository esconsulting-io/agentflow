"""Populate a rehearsal tenant through a running release's own API, and read the data back after an upgrade.

The migration rehearsal (`rehearse.py`) starts the baseline's `agentflow-serve` on the freshly migrated database and
calls `seed`, so the rows are exactly what that version writes: several users, custom agents, conversations with real
chat turns (answered by the scripted provider in `tests/stack_e2e/fake_llm_provider.py`), memories, MCP servers, a
skill, wiki pages, user settings, an evaluation question set, the tenant's budget enrollment with the usage rows the
turns record, and, when object storage is available, a file-backed knowledge base ingested by the baseline's own job
and a conversation attachment. After the candidate upgrade it starts the candidate's server and calls `verify`, which
reads every seeded object back through the API.

Only the standard library is used, like `rehearse.py`. Identities are dev-bypass users (`x-agentflow-user-id`), so the
server must run with `DEV_AUTH_BYPASS=true` and `LOCAL_DEVELOPMENT=true` in a development environment.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

# The scripted provider answers every Anthropic request; the model only has to be one the catalog knows.
CHAT_MODEL = "anthropic/claude-sonnet-4-6"
# The first is the default local developer (no user header): only that identity administers catalogs such as skills.
# The others are separate dev-bypass users, so per-user rows (conversations, grants, memories, settings) differ.
OWNER = "local-developer"
USERS = (OWNER, "rehearsal-analyst", "rehearsal-viewer")
CONVERSATIONS_PER_USER = 2
TURNS_PER_CONVERSATION = 3
MEMORIES_PER_USER = 2
KB_FILES = {
    "release-handbook.md": "# Release handbook\n\nCut releases with the Release cut workflow. Never push a tag.\n",
    "rollback.md": "# Rollback\n\nRedeploy a version that the rehearsal shows still starts on the new schema.\n",
}
INGESTION_TIMEOUT = 300.0
REQUEST_TIMEOUT = 120.0


class PopulateError(RuntimeError):
    """A seeding or verification request did not do what the product promises; the message says which."""


@dataclass(frozen=True)
class Response:
    status: int
    body: Any
    text: str


class Api:
    """A dev-bypass client for one tenant on one server."""

    def __init__(self, base_url: str, tenant: str, *, timeout: float = REQUEST_TIMEOUT) -> None:
        self.base_url = base_url.rstrip("/")
        self.tenant = tenant
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        *,
        user: str = USERS[0],
        json_body: Any = None,
        form: Mapping[str, str] | None = None,
        files: Sequence[tuple[str, str, bytes]] = (),
    ) -> Response:
        headers = {"x-agentflow-tenant": self.tenant, "Accept": "application/json"}
        if user != OWNER:
            headers["x-agentflow-user-id"] = user
        data = None
        if files or form:
            data, content_type = multipart(form or {}, files)
            headers["Content-Type"] = content_type
        elif json_body is not None:
            data = json.dumps(json_body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(f"{self.base_url}/api/v1{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as reply:
                status, raw = reply.status, reply.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        text = raw.decode(errors="replace")
        try:
            body = json.loads(text) if text.strip() else None
        except ValueError:
            body = None
        return Response(status, body, text)

    def call(self, method: str, path: str, *, expect: Sequence[int] = (200, 201, 202), **kwargs: Any) -> Any:
        response = self.request(method, path, **kwargs)
        if response.status not in expect:
            raise PopulateError(f"{method} {path} answered HTTP {response.status}: {response.text[:300]}")
        return response.body


def multipart(form: Mapping[str, str], files: Sequence[tuple[str, str, bytes]]) -> tuple[bytes, str]:
    """A multipart/form-data body: `form` fields, then `(field, filename, content)` files."""
    boundary = f"rehearsal-{uuid.uuid4().hex}"
    parts: list[bytes] = []
    for name, value in form.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for field, filename, content in files:
        header = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
            "Content-Type: text/plain\r\n\r\n"
        )
        parts.append(header.encode() + content + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def find_id(body: Any, *keys: str) -> str:
    """The first id under one of `keys` (the response object or one level of wrapper such as `{"agent": {...}}`)."""
    candidates = (
        [body] + [value for value in body.values() if isinstance(value, dict)] if isinstance(body, dict) else []
    )
    for candidate in candidates:
        for key in keys:
            value = candidate.get(key)
            if isinstance(value, (str, int)) and str(value):
                return str(value)
    raise PopulateError(f"no {'/'.join(keys)} in response {json.dumps(body)[:300]}")


def contains(body: Any, value: str) -> bool:
    """Whether `value` appears as a string anywhere in a JSON body (shapes differ between releases)."""
    if isinstance(body, str):
        return body == value
    if isinstance(body, dict):
        return any(contains(item, value) for item in body.values())
    if isinstance(body, list):
        return any(contains(item, value) for item in body)
    return False


def turn_completed(stream: str) -> bool:
    """A streamed chat turn completed: the root call's `end` reports success (see benchmarks/load/chat_events.py)."""
    events = [json.loads(line[6:]) for line in stream.splitlines() if line.startswith("data: {")]
    root = [event for event in events if event.get("call_id") and event.get("call_id") == event.get("root_call_id")]
    if any(event.get("type") in ("error", "run_cancelled") for event in root):
        return False
    end = next((event for event in root if event.get("type") == "end"), None)
    return bool(end and (end.get("content") or {}).get("success") is True)


# Seeding, one entity at a time. Each returns what `verify` reads back.


def seed_agents(api: Api) -> dict[str, Any]:
    agents = api.call("GET", "/agents")
    main = next((agent for agent in agents if agent.get("name") == "MainAgent"), agents[0] if agents else None)
    if main is None:
        raise PopulateError("the baseline lists no agents to chat with")
    created = []
    for name in ("RehearsalResearcher", "RehearsalWriter"):
        body = {
            "name": name,
            "description": f"{name} seeded by the migration rehearsal",
            "tool_ids": [],
            "knowledge_base_ids": [],
            "skill_ids": [],
            "artifact_type_ids": [],
            "guardrail_ids": [],
        }
        created.append(find_id(api.call("POST", "/agents", json_body=body), "id", "agent_id"))
    return {"chat_agent": str(main["id"]), "created": created}


def seed_conversations(api: Api, agent_id: str) -> list[dict[str, Any]]:
    conversations = []
    for user in USERS:
        for index in range(CONVERSATIONS_PER_USER):
            title = f"Rehearsal {user} {index}"
            body = {"agent_id": agent_id, "title": title}
            conversation = find_id(api.call("POST", "/conversations", user=user, json_body=body), "id")
            for turn in range(TURNS_PER_CONVERSATION):
                message = {
                    "message": f"Rehearsal question {turn} from {user}",
                    "message_id": f"msg_rehearsal_{uuid.uuid4().hex[:16]}",
                    "conversation_id": conversation,
                    "model": CHAT_MODEL,
                    "stream": True,
                }
                response = api.request("POST", f"/agents/{agent_id}/chat", user=user, json_body=message)
                if response.status != 200 or not turn_completed(response.text):
                    raise PopulateError(
                        f"chat turn {turn} in {conversation} did not complete (HTTP {response.status}): "
                        f"{response.text[-300:]}"
                    )
            conversations.append({"id": conversation, "user": user, "title": title, "turns": TURNS_PER_CONVERSATION})
    return conversations


def seed_memories(api: Api) -> list[dict[str, str]]:
    memories = []
    for user in USERS:
        for index in range(MEMORIES_PER_USER):
            body = {"content": f"{user} prefers release notes with rollback steps ({index})", "kind": "core"}
            memories.append(
                {"id": find_id(api.call("POST", "/memories", user=user, json_body=body), "id"), "user": user}
            )
    return memories


def seed_mcp_servers(api: Api) -> list[str]:
    servers = []
    for name in ("rehearsal-docs", "rehearsal-tickets"):
        # Unknown fields are rejected and the body changed across releases: send only the fields every release has.
        body = {
            "name": name,
            "display_name": name.title(),
            "endpoint_url": "https://mcp.invalid/mcp",
            "auth_type": "none",
        }
        servers.append(find_id(api.call("POST", "/mcp-servers", json_body=body), "id"))
    return servers


def seed_skill(api: Api) -> str:
    body = {"name": "rehearsal-skill", "description": "Seeded by the migration rehearsal", "body": "# Skill\n\nBody.\n"}
    return find_id(api.call("POST", "/skills", json_body=body), "id", "skill_id")


def seed_wiki(api: Api) -> list[str]:
    paths = ["rehearsal/overview.md", "rehearsal/notes.md"]
    for path in paths:
        api.call("PUT", "/wiki/page", json_body={"path": path, "content": f"# {path}\n\nSeeded.\n"})
    return paths


def seed_settings(api: Api) -> list[str]:
    for user in USERS:
        api.call("PATCH", "/settings", user=user, json_body={"settings": {"general": {"showReasoning": False}}})
    return list(USERS)


def seed_question_set(api: Api) -> str:
    body = {
        "name": "Rehearsal question set",
        "questions": [{"turns": [{"question": "What is a rehearsal?", "expected_answer": "An upgrade dry run."}]}],
    }
    return find_id(api.call("POST", "/evals/question-sets", json_body=body), "id", "question_set_id")


def wait_for_job(api: Api, job_id: str, *, timeout: float = INGESTION_TIMEOUT) -> str:
    deadline = time.monotonic() + timeout
    status = "unknown"
    while time.monotonic() < deadline:
        body = api.call("GET", f"/batches/{job_id}")
        status = str((body or {}).get("status", "unknown")).lower()
        if status in ("completed", "succeeded", "success", "done"):
            return status
        if status in ("failed", "cancelled", "canceled", "error"):
            raise PopulateError(f"ingestion job {job_id} ended {status}: {json.dumps(body)[:300]}")
        time.sleep(2)
    raise PopulateError(f"ingestion job {job_id} still {status} after {timeout:.0f}s")


def seed_knowledge_base(api: Api, create_row: Callable[[str], str] | None) -> dict[str, Any]:
    """A file-backed KB ingested by the baseline's own job.

    The product route creates it. Releases up to 0.3.0a216 answer that route with 500 (the KB row was inserted after
    its originals were uploaded; fixed by #2713), so for those `create_row` makes the row with the release's own
    `KnowledgeBase` model and the files still go through its documents route and ingestion job.
    """
    files = [("files", name, content.encode()) for name, content in KB_FILES.items()]
    response = api.request(
        "POST",
        "/knowledge-bases",
        form={
            "name": "Rehearsal handbook",
            "description": "Seeded by the migration rehearsal",
            "enable_llm_enrichment": "false",
        },
        files=files,
    )
    route = "POST /knowledge-bases"
    if response.status in (200, 201, 202):
        kb_id = find_id(response.body, "id", "knowledge_base_id", "kb_id")
        job_id = find_id(response.body, "job_id", "batch_id")
    elif response.status >= 500 and create_row is not None:
        kb_id = create_row("Rehearsal handbook")
        route = (
            "KnowledgeBase.save_to_database + POST /knowledge-bases/{id}/documents "
            f"(create route: HTTP {response.status})"
        )
        body = api.call("POST", f"/knowledge-bases/{kb_id}/documents", files=files)
        job_id = find_id(body, "job_id", "batch_id")
    else:
        raise PopulateError(f"POST /knowledge-bases answered HTTP {response.status}: {response.text[:300]}")
    wait_for_job(api, job_id)
    return {"id": kb_id, "files": sorted(KB_FILES), "route": route}


def seed_attachment(api: Api, conversation_id: str) -> str:
    body = api.call(
        "POST",
        "/attachments",
        form={"conversation_id": conversation_id},
        files=[("file", "rehearsal-notes.txt", b"Rehearsal attachment.\n")],
    )
    return find_id(body, "file_id", "id")


def prepare_budget(api: Api, *, timeout: float = 60.0) -> None:
    """Wait for startup enrollment through the idempotent prepare route before seeding paid turns."""
    deadline = time.monotonic() + timeout
    while True:
        response = api.request("POST", "/admin/budget/prepare")
        if response.status == 200:
            return
        remaining = deadline - time.monotonic()
        if response.status != 503 or remaining <= 0:
            raise PopulateError(f"POST /admin/budget/prepare answered HTTP {response.status}: {response.text[:300]}")
        time.sleep(min(1.0, remaining))


def seed(api: Api, *, storage: bool, create_kb_row: Callable[[str], str] | None = None) -> dict[str, Any]:
    """Populate the tenant and return the manifest `verify` checks; raises on the first request that fails."""
    prepare_budget(api)
    agents = seed_agents(api)
    manifest: dict[str, Any] = {
        "agents": agents,
        "conversations": seed_conversations(api, agents["chat_agent"]),
        "memories": seed_memories(api),
        "mcp_servers": seed_mcp_servers(api),
        "skills": [seed_skill(api)],
        "wiki_pages": seed_wiki(api),
        "settings_users": seed_settings(api),
        "question_sets": [seed_question_set(api)],
        "knowledge_bases": [],
        "attachments": [],
    }
    if storage:
        manifest["knowledge_bases"].append(seed_knowledge_base(api, create_kb_row))
        manifest["attachments"].append(seed_attachment(api, manifest["conversations"][0]["id"]))
    manifest["counts"] = counts(manifest, storage=storage)
    return manifest


def counts(manifest: Mapping[str, Any], *, storage: bool) -> dict[str, Any]:
    """What was seeded, for the evidence and the release notes."""
    return {
        "users": len(USERS),
        "agents": len(manifest["agents"]["created"]),
        "conversations": len(manifest["conversations"]),
        "chat_turns": sum(item["turns"] for item in manifest["conversations"]),
        "memories": len(manifest["memories"]),
        "mcp_servers": len(manifest["mcp_servers"]),
        "skills": len(manifest["skills"]),
        "wiki_pages": len(manifest["wiki_pages"]),
        "question_sets": len(manifest["question_sets"]),
        "knowledge_bases": len(manifest["knowledge_bases"]),
        "kb_files": sum(len(kb["files"]) for kb in manifest["knowledge_bases"]),
        "attachments": len(manifest["attachments"]),
        "object_storage": storage,
    }


def summarize(seeded: Mapping[str, Any]) -> str:
    """One short phrase for a table cell, such as `3 users, 6 conversations (18 turns), 1 KB (2 files)`."""
    parts = [
        f"{seeded['users']} users",
        f"{seeded['agents']} agents",
        f"{seeded['conversations']} conversations ({seeded['chat_turns']} turns)",
        f"{seeded['memories']} memories",
        f"{seeded['mcp_servers']} MCP servers",
        f"{seeded['skills']} skill",
        f"{seeded['wiki_pages']} wiki pages",
        f"{seeded['question_sets']} question set",
    ]
    if seeded.get("object_storage"):
        parts += [f"{seeded['knowledge_bases']} KB ({seeded['kb_files']} files)", f"{seeded['attachments']} attachment"]
    else:
        parts.append("no KB or attachment (no object storage)")
    return ", ".join(parts)


def _paged_conversations(api: Api, user: str) -> list[Any]:
    pages: list[Any] = []
    path = "/conversations?limit=100"
    for _ in range(20):
        body = api.call("GET", path, user=user)
        pages.append(body)
        cursor = (body or {}).get("next_cursor") if isinstance(body, dict) else None
        if not (isinstance(body, dict) and body.get("has_more") and cursor):
            break
        path = f"/conversations?limit=100&cursor={urllib.request.quote(str(cursor))}"
    return pages


def verify(api: Api, manifest: Mapping[str, Any]) -> list[str]:
    """Read every seeded object back; return what is missing or unreadable (empty when all of it survived)."""
    problems: list[str] = []

    def check(what: str, read: Callable[[], bool]) -> None:
        try:
            if not read():
                problems.append(f"{what}: not found")
        except PopulateError as exc:
            problems.append(f"{what}: {exc}")

    for agent in manifest["agents"]["created"]:
        check(f"agent {agent}", lambda agent=agent: contains(api.call("GET", f"/agents/{agent}"), agent))
    for conversation in manifest["conversations"]:
        cid, user = conversation["id"], conversation["user"]
        check(
            f"conversation {cid} in {user}'s list",
            lambda cid=cid, user=user: contains(_paged_conversations(api, user), cid),
        )

        def messages(cid: str = cid, user: str = user, turns: int = conversation["turns"]) -> bool:
            body = api.call("GET", f"/conversations/{cid}/messages", user=user)
            return all(contains_text(body, f"Rehearsal question {turn} from {user}") for turn in range(turns))

        check(f"the {conversation['turns']} turns of conversation {cid}", messages)
    for memory in manifest["memories"]:
        check(
            f"memory {memory['id']}",
            lambda memory=memory: contains(api.call("GET", "/memories", user=memory["user"]), memory["id"]),
        )
    for server in manifest["mcp_servers"]:
        check(f"MCP server {server}", lambda server=server: contains(api.call("GET", "/mcp-servers"), server))
    for skill in manifest["skills"]:
        check(f"skill {skill}", lambda skill=skill: contains(api.call("GET", "/skills"), skill))
    for path in manifest["wiki_pages"]:
        check(
            f"wiki page {path}",
            lambda path=path: contains_text(
                api.call("GET", f"/wiki/page?path={urllib.request.quote(path)}"), f"# {path}"
            ),
        )
    for user in manifest["settings_users"]:
        check(
            f"{user}'s settings",
            lambda user=user: contains_value(api.call("GET", "/settings", user=user), "showReasoning", False),
        )
    for question_set in manifest["question_sets"]:
        check(
            f"question set {question_set}",
            lambda question_set=question_set: contains(api.call("GET", "/evals/question-sets"), question_set),
        )
    for kb in manifest["knowledge_bases"]:
        check(f"knowledge base {kb['id']}", lambda kb=kb: contains(api.call("GET", "/knowledge-bases"), kb["id"]))
        # Indexed documents are stored under generated object names, so count them rather than match file names.
        check(
            f"the {len(kb['files'])} indexed files of knowledge base {kb['id']}",
            lambda kb=kb: (
                count_key(api.call("GET", f"/knowledge-bases/{kb['id']}/documents"), "document_id") >= len(kb["files"])
            ),
        )
    for attachment in manifest["attachments"]:
        check(
            f"attachment {attachment}",
            lambda attachment=attachment: contains(api.call("GET", "/attachments"), attachment),
        )
    check("the tenant budget", lambda: api.call("GET", "/admin/budget") is not None)
    return problems


def contains_text(body: Any, text: str) -> bool:
    """Whether `text` appears inside any string in a JSON body."""
    if isinstance(body, str):
        return text in body
    if isinstance(body, dict):
        return any(contains_text(item, text) for item in body.values())
    if isinstance(body, list):
        return any(contains_text(item, text) for item in body)
    return False


def count_key(body: Any, key: str) -> int:
    """How many objects in a JSON body carry `key`."""
    if isinstance(body, dict):
        return int(key in body) + sum(count_key(item, key) for item in body.values())
    if isinstance(body, list):
        return sum(count_key(item, key) for item in body)
    return 0


def contains_value(body: Any, key: str, value: Any) -> bool:
    """Whether `key` maps to `value` anywhere in a JSON body."""
    if isinstance(body, dict):
        return any(k == key and v is value or contains_value(v, key, value) for k, v in body.items())
    if isinstance(body, list):
        return any(contains_value(item, key, value) for item in body)
    return False
