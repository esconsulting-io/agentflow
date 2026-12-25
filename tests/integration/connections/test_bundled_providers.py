"""The bundled Google Drive, GitHub and Notion providers, end to end with only the providers' HTTP faked.

Members connect each provider through the API (state, PKCE, token exchange, identity and encrypted storage run
for real against PostgreSQL), and the providers' real tools run through ``Tool.run`` against recorded provider
responses.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
import json
import sys
from typing import Any
from urllib.parse import parse_qs, urlsplit
import uuid

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import connections as connections_endpoints
from agentflow_core.connections.oauth_broker import ConnectionReauthRequiredError, fresh_connection_secret
from agentflow_core.connections.providers import (
    BUNDLED_CONNECTION_PROVIDERS_PACKAGE,
    ConnectionProviderConfigurationError,
    bundled_connection_provider,
    bundled_connection_provider_ids,
)
from agentflow_core.connections.store import get_connection
from agentflow_core.database.connection import get_database
from agentflow_core.models.executable import EventType
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS
from agentflow_core.tools.connection_providers import load_connection_providers
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.connections import CALLBACK_URL, COMPLETION_URL
from tests.fixtures.prerequisites import session_tenant
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.asyncio,
    pytest.mark.usefixtures("bound_connection_tenant"),
]

PROVIDER_IDS = ("google_drive", "github", "notion")
PROVIDER_SETTINGS = {
    "CONNECTIONS_GOOGLE_DRIVE_CLIENT_ID": "drive-client.apps.googleusercontent.com",
    "CONNECTIONS_GOOGLE_DRIVE_CLIENT_SECRET": "drive-client-secret",
    "CONNECTIONS_GOOGLE_DRIVE_PICKER_APP_ID": "123456789012",
    "CONNECTIONS_GOOGLE_DRIVE_PICKER_DEVELOPER_KEY": "drive-browser-key",
    "CONNECTIONS_GITHUB_CLIENT_ID": "Iv1.github-client",
    "CONNECTIONS_GITHUB_CLIENT_SECRET": "github-client-secret",
    "CONNECTIONS_NOTION_CLIENT_ID": "notion-client",
    "CONNECTIONS_NOTION_CLIENT_SECRET": "notion-client-secret",
}
DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
NOTION_PAGE_ID = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"


Handler = Callable[[httpx.Request], httpx.Response]


@dataclass
class ProviderApi:
    """Recorded endpoints of the three providers, keyed by method and URL without the query."""

    routes: dict[tuple[str, str], Handler] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)

    def route(self, method: str, url: str, handler: Handler | httpx.Response) -> None:
        self.routes[(method, url)] = handler if callable(handler) else (lambda _request, response=handler: response)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        key = (request.method, str(request.url.copy_with(query=None)))
        handler = self.routes.get(key)
        if handler is None:
            return httpx.Response(404, json={"message": f"unrouted {key}"})
        return handler(request)

    def sent(self, method: str, url: str) -> list[httpx.Request]:
        return [
            request
            for request in self.requests
            if request.method == method and str(request.url.copy_with(query=None)) == url
        ]


def _form(request: httpx.Request) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(request.content.decode()).items()}


def _unload(provider_ids: tuple[str, ...]) -> None:
    for provider_id in provider_ids:
        CONNECTION_PROVIDERS.pop(provider_id, None)
        for binding in bundled_connection_provider(provider_id).tool_bindings:
            registered = tool_registry._tools_by_name.pop(binding.tool_name, None)
            if registered is not None:
                tool_registry._tools_by_id.pop(registered.id, None)
        sys.modules.pop(f"{BUNDLED_CONNECTION_PROVIDERS_PACKAGE}.{provider_id}.tools", None)


@pytest.fixture
def providers(connection_environment: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    del connection_environment
    for name, value in PROVIDER_SETTINGS.items():
        monkeypatch.setenv(name, value)
    already = [provider_id for provider_id in PROVIDER_IDS if provider_id in CONNECTION_PROVIDERS]
    assert already == [], f"providers loaded outside this fixture: {already}"
    load_connection_providers(PROVIDER_IDS)
    try:
        yield
    finally:
        _unload(PROVIDER_IDS)


@pytest.fixture
def fake_provider_api(providers: None, monkeypatch: pytest.MonkeyPatch) -> ProviderApi:
    del providers
    provider_api = ProviderApi()
    transport = httpx.MockTransport(provider_api.handle)
    monkeypatch.setattr(
        "agentflow_core.connections.oauth_broker.oauth_http_client",
        lambda: httpx.AsyncClient(transport=transport, follow_redirects=False),
    )
    monkeypatch.setattr("agentflow_core.connections.runtime.connection_http_transport", lambda: transport)
    return provider_api


@dataclass
class Member:
    client: httpx.AsyncClient
    user_id: str


@pytest_asyncio.fixture
async def member(fake_provider_api: ProviderApi) -> AsyncIterator[Member]:
    del fake_provider_api
    principal = authenticated_principal_fixture(
        user_id=RealTestDataFactory.create_unique_id("bundled-provider-member"), tenant_name=session_tenant()
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(connections_endpoints.router, prefix="/api/v1")
    app.dependency_overrides[connections_endpoints.get_current_user] = lambda: principal
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver/api/v1") as client:
        yield Member(client=client, user_id=principal.user_id)


async def _connect(member: Member, provider_id: str, capability: str) -> tuple[dict[str, Any], dict[str, list[str]]]:
    started = await member.client.post(
        "/connections/oauth-flows",
        json={"provider_id": provider_id, "capabilities": [capability], "completion_url": COMPLETION_URL},
    )
    assert started.status_code == 201, started.text
    flow = started.json()
    query = parse_qs(urlsplit(flow["authorization_url"]).query)
    assert query["redirect_uri"] == [CALLBACK_URL]
    assert query["code_challenge_method"] == ["S256"]
    completed = await member.client.post(
        f"/connections/oauth-flows/{flow['flow_id']}/complete", json={"code": f"code-{provider_id}"}
    )
    assert completed.status_code == 200, completed.text
    return completed.json(), query


def _route_google_oauth(fake_provider_api: ProviderApi) -> None:
    def token(request: httpx.Request) -> httpx.Response:
        form = _form(request)
        assert form["client_id"] == PROVIDER_SETTINGS["CONNECTIONS_GOOGLE_DRIVE_CLIENT_ID"]
        assert form["client_secret"] == PROVIDER_SETTINGS["CONNECTIONS_GOOGLE_DRIVE_CLIENT_SECRET"]
        assert "Authorization" not in request.headers
        return httpx.Response(
            200,
            json={
                "access_token": "ya29.drive-access",
                "refresh_token": "1//drive-refresh",
                "expires_in": 3599,
                "token_type": "Bearer",
                "scope": f"openid https://www.googleapis.com/auth/userinfo.email {DRIVE_FILE_SCOPE}",
                "id_token": "header.payload.signature",
            },
        )

    fake_provider_api.route("POST", "https://oauth2.googleapis.com/token", token)
    fake_provider_api.route(
        "GET",
        "https://openidconnect.googleapis.com/v1/userinfo",
        httpx.Response(200, json={"sub": "110248495921238986420", "email": "member@example.com"}),
    )


def _route_github_oauth(fake_provider_api: ProviderApi, *, refresh: httpx.Response | None = None) -> None:
    def token(request: httpx.Request) -> httpx.Response:
        form = _form(request)
        assert form["client_secret"] == PROVIDER_SETTINGS["CONNECTIONS_GITHUB_CLIENT_SECRET"]
        assert request.headers["Accept"] == "application/json"
        if form["grant_type"] == "refresh_token":
            assert refresh is not None
            return refresh
        return httpx.Response(
            200,
            json={
                "access_token": "ghu_member",
                "expires_in": 28800,
                "refresh_token": "ghr_member",
                "refresh_token_expires_in": 15897600,
                "scope": "",
                "token_type": "bearer",
            },
        )

    def user(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-GitHub-Api-Version"] == "2022-11-28"
        return httpx.Response(200, json={"id": 583231, "login": "octocat"})

    fake_provider_api.route("POST", "https://github.com/login/oauth/access_token", token)
    fake_provider_api.route("GET", "https://api.github.com/user", user)


def _route_notion_oauth(fake_provider_api: ProviderApi) -> None:
    def token(request: httpx.Request) -> httpx.Response:
        assert request.headers["Content-Type"] == "application/json"
        expected = base64.b64encode(b"notion-client:notion-client-secret").decode()
        assert request.headers["Authorization"] == f"Basic {expected}"
        body = json.loads(request.content)
        assert body["grant_type"] == "authorization_code" and body["code"] == "code-notion"
        assert body["redirect_uri"] == CALLBACK_URL and body["code_verifier"]
        assert "client_secret" not in body and "client_id" not in body
        return httpx.Response(
            200,
            json={
                "access_token": "ntn_member",
                "token_type": "bearer",
                "bot_id": "6b29fc4b-3b27-4a40-9d84-7d0e9cc0c2a1",
                "workspace_id": "c3f0e4e2-0b2b-4c5d-9a84-0f6a8e7b2c11",
                "workspace_name": "Acme",
                "owner": {"type": "user", "user": {"object": "user", "id": "user-1"}},
            },
        )

    def me(request: httpx.Request) -> httpx.Response:
        assert request.headers["Notion-Version"] == "2022-06-28"
        return httpx.Response(
            200,
            json={
                "object": "user",
                "id": "6b29fc4b-3b27-4a40-9d84-7d0e9cc0c2a1",
                "type": "bot",
                "bot": {"owner": {"type": "user"}, "workspace_name": "Acme"},
            },
        )

    fake_provider_api.route("POST", "https://api.notion.com/v1/oauth/token", token)
    fake_provider_api.route("GET", "https://api.notion.com/v1/users/me", me)


async def _run_tool(name: str, arguments: dict[str, Any], *, user_id: str) -> tuple[Any, dict[str, Any] | None]:
    set_full_context_fixture(bearer_token=None, tenant_id=session_tenant(), user_id=user_id)
    registered = tool_registry.get_tool(name)
    assert registered is not None
    runtime = build_tool_runtime_context(
        call_id=f"call_{uuid.uuid4().hex[:12]}", tenant_id=session_tenant(), user_id=user_id
    )
    events = [event async for event in registered.run(input=json.dumps(arguments), runtime=runtime)]
    errors = [event for event in events if event.type == EventType.ERROR]
    if errors:
        return None, errors[0].content
    [end] = [event for event in events if event.type == EventType.END]
    return end.content["result"], None


async def test_members_see_the_enabled_providers_with_the_google_picker_settings(member: Member) -> None:
    response = await member.client.get("/connections/providers")

    assert response.status_code == 200, response.text
    by_id = {item["provider_id"]: item for item in response.json()}
    assert set(PROVIDER_IDS) <= set(by_id)
    assert by_id["google_drive"]["icon"] == "google_drive"
    assert by_id["google_drive"]["capabilities"] == ["drive.files.read"]
    assert by_id["google_drive"]["public_settings"] == {
        "picker_client_id": "drive-client.apps.googleusercontent.com",
        "picker_app_id": "123456789012",
        "picker_developer_key": "drive-browser-key",
    }
    assert by_id["github"]["public_settings"] == {} and by_id["github"]["icon"] == "code_bracket"
    assert by_id["notion"]["capabilities"] == ["content.read"]


async def test_google_drive_connects_with_only_the_drive_file_scope_and_reads_picked_files(
    fake_provider_api: ProviderApi, member: Member
) -> None:
    _route_google_oauth(fake_provider_api)
    summary, authorize = await _connect(member, "google_drive", "drive.files.read")

    assert authorize["scope"] == [f"openid https://www.googleapis.com/auth/userinfo.email {DRIVE_FILE_SCOPE}"]
    assert authorize["access_type"] == ["offline"] and authorize["prompt"] == ["consent"]
    assert summary["label"] == "member@example.com"
    assert summary["external_account_id"] == "110248495921238986420"
    assert summary["granted_capabilities"] == ["drive.files.read"]
    assert summary["offline"] is True

    drive = "https://www.googleapis.com/drive/v3"
    picked = {
        "id": "1AbCdEfGhIjKlMnOpQrStUvWxYz",
        "name": "Q3 plan",
        "mimeType": "application/vnd.google-apps.document",
        "modifiedTime": "2026-11-20T10:00:00.000Z",
        "webViewLink": "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/edit",
        "owners": [{"displayName": "Member", "emailAddress": "member@example.com"}],
    }
    fake_provider_api.route(
        "GET", f"{drive}/files", httpx.Response(200, json={"files": [picked], "nextPageToken": "page-2"})
    )
    fake_provider_api.route("GET", f"{drive}/files/{picked['id']}", httpx.Response(200, json=picked))
    fake_provider_api.route(
        "GET", f"{drive}/files/{picked['id']}/export", httpx.Response(200, text="Ship the connections work.")
    )

    found, error = await _run_tool("search_google_drive_files", {"query": "Q3 'plan'"}, user_id=member.user_id)
    assert error is None, error
    assert found["files"] == [{**picked, "size": None}]
    assert found["next_page_token"] == "page-2"
    [search] = fake_provider_api.sent("GET", f"{drive}/files")
    assert search.headers["Authorization"] == "Bearer ya29.drive-access"
    assert search.url.params["q"] == (
        "trashed = false and (name contains 'Q3 \\'plan\\'' or fullText contains 'Q3 \\'plan\\'')"
    )
    assert "orderBy" not in search.url.params

    read, error = await _run_tool("read_google_drive_file", {"file_id": picked["id"]}, user_id=member.user_id)
    assert error is None, error
    assert read["content"] == "Ship the connections work."
    assert read["content_trust"] == "untrusted_web"
    [export] = fake_provider_api.sent("GET", f"{drive}/files/{picked['id']}/export")
    assert export.url.params["mimeType"] == "text/plain"


async def test_google_drive_refuses_binary_files(fake_provider_api: ProviderApi, member: Member) -> None:
    _route_google_oauth(fake_provider_api)
    await _connect(member, "google_drive", "drive.files.read")
    file_id = "1PdfFileIdentifier0000"
    fake_provider_api.route(
        "GET",
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        httpx.Response(
            200,
            json={
                "id": file_id,
                "name": "scan.pdf",
                "mimeType": "application/pdf",
                "modifiedTime": "2026-11-20T10:00:00.000Z",
                "webViewLink": "https://drive.google.com/file/d/x/view",
                "size": "2048",
            },
        ),
    )

    result, error = await _run_tool("read_google_drive_file", {"file_id": file_id}, user_id=member.user_id)

    assert result is None and error is not None
    assert error["error_type"] == "UNSUPPORTED_FILE_TYPE"


async def test_github_connects_through_the_app_without_scopes_and_reads_code(
    fake_provider_api: ProviderApi, member: Member
) -> None:
    _route_github_oauth(fake_provider_api)
    summary, authorize = await _connect(member, "github", "repos.read")

    assert "scope" not in authorize
    assert summary["label"] == "octocat" and summary["external_account_id"] == "583231"
    assert summary["granted_capabilities"] == ["repos.read"] and summary["granted_scopes"] == []

    content = base64.b64encode(b"def parse_config():\n    return {}\n").decode()
    fake_provider_api.route(
        "GET",
        "https://api.github.com/repos/octo-org/octo-repo/contents/src/config%20loader.py",
        httpx.Response(
            200,
            json={"type": "file", "encoding": "base64", "content": content, "size": 33, "path": "src/config loader.py"},
        ),
    )
    fake_provider_api.route(
        "GET",
        "https://api.github.com/search/code",
        httpx.Response(
            200,
            json={
                "total_count": 1,
                "items": [
                    {
                        "path": "src/config loader.py",
                        "html_url": "https://github.com/octo-org/octo-repo/blob/main/src/config%20loader.py",
                        "repository": {"full_name": "octo-org/octo-repo"},
                    }
                ],
            },
        ),
    )

    found, error = await _run_tool("search_github_code", {"query": "parse_config"}, user_id=member.user_id)
    assert error is None, error
    assert found["items"] == [
        {
            "repository": "octo-org/octo-repo",
            "path": "src/config loader.py",
            "html_url": "https://github.com/octo-org/octo-repo/blob/main/src/config%20loader.py",
        }
    ]
    read, error = await _run_tool(
        "read_github_file",
        {"repository": "octo-org/octo-repo", "path": "src/config loader.py", "ref": "main"},
        user_id=member.user_id,
    )
    assert error is None, error
    assert read["content"] == "def parse_config():\n    return {}\n"
    [request] = fake_provider_api.sent(
        "GET", "https://api.github.com/repos/octo-org/octo-repo/contents/src/config%20loader.py"
    )
    assert request.url.params["ref"] == "main"
    assert request.headers["Accept"] == "application/vnd.github+json"
    assert request.headers["Authorization"] == "Bearer ghu_member"

    escaped, error = await _run_tool(
        "read_github_file", {"repository": "octo-org/octo-repo", "path": "../../user"}, user_id=member.user_id
    )
    assert escaped is None and error is not None and error["error_type"] == "VALIDATION_ERROR"


async def test_github_reads_issues_and_pull_requests(fake_provider_api: ProviderApi, member: Member) -> None:
    _route_github_oauth(fake_provider_api)
    await _connect(member, "github", "repos.read")
    repo = "https://api.github.com/repos/octo-org/octo-repo"
    issue = {
        "repository_url": repo,
        "number": 7,
        "title": "Drive picker",
        "state": "open",
        "pull_request": {"url": f"{repo}/pulls/7"},
        "user": {"login": "octocat"},
        "labels": [{"name": "connections"}],
        "comments": 1,
        "html_url": "https://github.com/octo-org/octo-repo/pull/7",
        "created_at": "2026-11-01T00:00:00Z",
        "updated_at": "2026-11-02T00:00:00Z",
        "body": "Adds the picker.",
    }
    fake_provider_api.route("GET", f"{repo}/issues/7", httpx.Response(200, json=issue))
    fake_provider_api.route(
        "GET",
        f"{repo}/issues/7/comments",
        httpx.Response(200, json=[{"user": None, "created_at": "2026-11-02T00:00:00Z", "body": "Looks good."}]),
    )
    fake_provider_api.route(
        "GET",
        f"{repo}/pulls/7",
        httpx.Response(
            200,
            json={
                "number": 7,
                "title": "Drive picker",
                "state": "open",
                "draft": False,
                "merged": False,
                "user": {"login": "octocat"},
                "base": {"ref": "main"},
                "head": {"ref": "feat/picker"},
                "body": "Adds the picker.",
                "html_url": "https://github.com/octo-org/octo-repo/pull/7",
                "additions": 3,
                "deletions": 1,
                "changed_files": 1,
            },
        ),
    )
    fake_provider_api.route(
        "GET",
        f"{repo}/pulls/7/files",
        httpx.Response(
            200,
            json=[{"filename": "picker.ts", "status": "modified", "additions": 3, "deletions": 1, "patch": "@@ -1 +1"}],
        ),
    )

    read_issue, error = await _run_tool(
        "get_github_issue", {"repository": "octo-org/octo-repo", "number": 7}, user_id=member.user_id
    )
    assert error is None, error
    assert read_issue["is_pull_request"] is True and read_issue["repository"] == "octo-org/octo-repo"
    assert read_issue["comment_list"] == [{"author": None, "created_at": "2026-11-02T00:00:00Z", "body": "Looks good."}]

    pull, error = await _run_tool(
        "get_github_pull_request", {"repository": "octo-org/octo-repo", "number": 7}, user_id=member.user_id
    )
    assert error is None, error
    assert pull["head"] == "feat/picker" and pull["files"][0]["patch"] == "@@ -1 +1"


async def test_github_reports_a_dead_refresh_token_with_http_200_and_needs_reauth(
    fake_provider_api: ProviderApi, member: Member
) -> None:
    _route_github_oauth(fake_provider_api, refresh=httpx.Response(200, json={"error": "bad_refresh_token"}))
    summary, _ = await _connect(member, "github", "repos.read")
    async with (await get_database()).async_session_factory() as session:
        record = await get_connection(session, connection_id=summary["id"])
    assert record is not None

    with pytest.raises(ConnectionReauthRequiredError):
        await fresh_connection_secret(record, force=True)

    async with (await get_database()).async_session_factory() as session:
        flagged = await get_connection(session, connection_id=summary["id"])
    assert flagged is not None
    assert flagged.status == "needs_reauth" and flagged.last_error_code == "bad_refresh_token"


async def test_notion_connects_with_a_json_token_request_and_reads_pages(
    fake_provider_api: ProviderApi, member: Member
) -> None:
    _route_notion_oauth(fake_provider_api)
    summary, authorize = await _connect(member, "notion", "content.read")

    assert "scope" not in authorize and authorize["owner"] == ["user"]
    assert summary["label"] == "Acme"
    assert summary["external_account_id"] == "6b29fc4b-3b27-4a40-9d84-7d0e9cc0c2a1"
    assert summary["offline"] is False and summary["token_expires_at"] is None

    notion = "https://api.notion.com/v1"
    page_id = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    title = [{"plain_text": "Launch plan"}]
    fake_provider_api.route(
        "POST",
        f"{notion}/search",
        httpx.Response(
            200,
            json={
                "results": [
                    {
                        "object": "page",
                        "id": page_id,
                        "url": "https://www.notion.so/Launch-plan",
                        "last_edited_time": "2026-11-20T10:00:00.000Z",
                        "properties": {"Name": {"type": "title", "title": title}},
                    }
                ],
                "next_cursor": None,
            },
        ),
    )
    fake_provider_api.route(
        "GET",
        f"{notion}/blocks/{NOTION_PAGE_ID}/children",
        httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "b1",
                        "type": "heading_1",
                        "has_children": False,
                        "heading_1": {"rich_text": [{"plain_text": "Goals"}]},
                    },
                    {
                        "id": "b2",
                        "type": "to_do",
                        "has_children": False,
                        "to_do": {"rich_text": [{"plain_text": "Connect Drive"}], "checked": True},
                    },
                    {"id": "b3", "type": "image", "has_children": False, "image": {}},
                ],
                "next_cursor": "cursor-2",
            },
        ),
    )
    fake_provider_api.route(
        "GET", f"{notion}/blocks/{NOTION_PAGE_ID}", httpx.Response(200, json={"id": page_id, "type": "child_page"})
    )
    fake_provider_api.route(
        "GET",
        f"{notion}/pages/{NOTION_PAGE_ID}",
        httpx.Response(
            200,
            json={
                "object": "page",
                "id": page_id,
                "url": "https://www.notion.so/Launch-plan",
                "last_edited_time": "2026-11-20T10:00:00.000Z",
                "properties": {
                    "Name": {"type": "title", "title": title},
                    "Status": {"type": "status", "status": {"name": "In progress"}},
                    "Tags": {"type": "multi_select", "multi_select": [{"name": "launch"}]},
                },
            },
        ),
    )

    found, error = await _run_tool("search_notion", {"query": "launch", "object_type": "page"}, user_id=member.user_id)
    assert error is None, error
    assert found["results"][0]["title"] == "Launch plan"
    [search] = fake_provider_api.sent("POST", f"{notion}/search")
    assert search.headers["Notion-Version"] == "2022-06-28"
    assert json.loads(search.content)["filter"] == {"property": "object", "value": "page"}

    page, error = await _run_tool("read_notion_page", {"page_id": page_id}, user_id=member.user_id)
    assert error is None, error
    assert page["title"] == "Launch plan"
    assert page["properties"] == {"Name": "Launch plan", "Status": "In progress", "Tags": ["launch"]}
    assert page["blocks"] == [
        {"id": "b1", "type": "heading_1", "has_children": False, "text": "Goals"},
        {"id": "b2", "type": "to_do", "has_children": False, "text": "Connect Drive", "checked": True},
        {"id": "b3", "type": "image", "has_children": False},
    ]
    assert page["next_cursor"] == "cursor-2"


async def test_notion_queries_database_rows(fake_provider_api: ProviderApi, member: Member) -> None:
    _route_notion_oauth(fake_provider_api)
    await _connect(member, "notion", "content.read")
    fake_provider_api.route(
        "POST",
        f"https://api.notion.com/v1/databases/{NOTION_PAGE_ID}/query",
        httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "row-1",
                        "url": "https://www.notion.so/row-1",
                        "last_edited_time": "2026-11-20T10:00:00.000Z",
                        "properties": {
                            "Name": {"type": "title", "title": [{"plain_text": "Acme"}]},
                            "ARR": {"type": "number", "number": 120000},
                            "Renewal": {"type": "date", "date": {"start": "2027-01-01", "end": None}},
                        },
                    }
                ],
                "next_cursor": None,
            },
        ),
    )

    rows, error = await _run_tool("query_notion_database", {"database_id": NOTION_PAGE_ID}, user_id=member.user_id)

    assert error is None, error
    assert rows["rows"][0]["properties"] == {
        "Name": "Acme",
        "ARR": 120000,
        "Renewal": {"start": "2027-01-01", "end": None},
    }


async def test_a_provider_tool_without_a_connection_asks_to_connect(
    fake_provider_api: ProviderApi, member: Member
) -> None:
    del fake_provider_api
    result, error = await _run_tool("search_notion", {}, user_id=member.user_id)

    assert result is None and error is not None
    assert error["error_type"] == "CONNECTION_REQUIRED"
    [missing] = error["error_info"]["details"]["connection_required"]
    assert missing["provider_id"] == "notion" and missing["reason"] == "not_connected"


async def test_provider_api_errors_are_reported_with_the_providers_message(
    fake_provider_api: ProviderApi, member: Member
) -> None:
    _route_google_oauth(fake_provider_api)
    await _connect(member, "google_drive", "drive.files.read")
    fake_provider_api.route(
        "GET",
        "https://www.googleapis.com/drive/v3/files/1MissingFileIdentifier",
        httpx.Response(404, json={"error": {"code": 404, "message": "File not found: 1MissingFileIdentifier."}}),
    )

    result, error = await _run_tool(
        "read_google_drive_file", {"file_id": "1MissingFileIdentifier"}, user_id=member.user_id
    )

    assert result is None and error is not None
    assert error["error_type"] == "CONNECTION_PROVIDER_ERROR"
    assert error["error_info"]["details"]["http_status"] == 404
    assert "File not found" in error["error_message"]


def test_bundled_providers_exclude_the_template() -> None:
    assert set(bundled_connection_provider_ids()) == set(PROVIDER_IDS)
    with pytest.raises(ConnectionProviderConfigurationError, match="AGENTFLOW_CONNECTION_PROVIDERS names an unknown"):
        bundled_connection_provider("_template")


def test_an_enabled_provider_without_its_settings_fails_loudly(
    connection_environment: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    del connection_environment
    monkeypatch.setenv("CONNECTIONS_GOOGLE_DRIVE_CLIENT_ID", "drive-client")
    monkeypatch.setenv("CONNECTIONS_GOOGLE_DRIVE_CLIENT_SECRET", "drive-secret")
    monkeypatch.delenv("CONNECTIONS_GOOGLE_DRIVE_PICKER_APP_ID", raising=False)
    monkeypatch.delenv("CONNECTIONS_GOOGLE_DRIVE_PICKER_DEVELOPER_KEY", raising=False)
    try:
        with pytest.raises(ConnectionProviderConfigurationError) as raised:
            load_connection_providers(("google_drive",))
        assert "CONNECTIONS_GOOGLE_DRIVE_PICKER_APP_ID" in str(raised.value)
        assert "google_drive" not in CONNECTION_PROVIDERS
        with pytest.raises(
            ConnectionProviderConfigurationError, match="AGENTFLOW_CONNECTION_PROVIDERS names an unknown"
        ):
            load_connection_providers(("dropbox",))
    finally:
        _unload(("google_drive",))


async def test_a_connection_flow_for_a_disabled_provider_is_refused(member: Member) -> None:
    CONNECTION_PROVIDERS.pop("notion")
    started = await member.client.post(
        "/connections/oauth-flows",
        json={"provider_id": "notion", "capabilities": ["content.read"], "completion_url": COMPLETION_URL},
    )

    assert started.status_code == 422
    assert "Unknown connection provider 'notion'" in started.text
