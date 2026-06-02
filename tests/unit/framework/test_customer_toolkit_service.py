from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from framework.services import customer_toolkit_service as module
from framework.services.tool_service import ToolData, tool_runtime_from_data

pytestmark = pytest.mark.unit


def _manifest(tool_name: str = "customer_echo") -> dict[str, Any]:
    return {
        "toolkit_id": "acme_tools",
        "name": "Acme Tools",
        "version": "1.0.0",
        "tools": [
            {
                "name": tool_name,
                "description": "Echo a value.",
                "function_code": f"def {tool_name}(value: str) -> dict:\n    return {{'value': value}}\n",
                "args_schema": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
            }
        ],
    }


class _NoopAsyncTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _NoopAsyncSession:
    def begin(self):
        return _NoopAsyncTransaction()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def execute(self, *_args, **_kwargs):
        return None


class _RecordingAssignmentSession(_NoopAsyncSession):
    def __init__(self, assignments: list[tuple[str, str]]) -> None:
        self.assignments = assignments

    async def execute(self, *args, **_kwargs):
        if len(args) > 1 and isinstance(args[1], dict) and "agent_id" in args[1] and "tool_name" in args[1]:
            self.assignments.append((args[1]["agent_id"], args[1]["tool_name"]))
        return None


class _ConfigPreservingAssignmentSession(_NoopAsyncSession):
    def __init__(self, configs: dict[tuple[str, str], dict[str, Any]]) -> None:
        self.configs = configs

    async def execute(self, *args, **_kwargs):
        if len(args) > 1 and isinstance(args[1], dict) and "agent_id" in args[1] and "tool_name" in args[1]:
            params = args[1]
            key = (params["agent_id"], params["tool_name"])
            if key not in self.configs or not params.get("preserve_existing_config"):
                self.configs[key] = json.loads(params["config"])
        return None


class _ToolkitDbSessionMixin:
    def async_session_factory(self):
        return _NoopAsyncSession()


def test_preview_customer_toolkit_manifest_accepts_minimal_toolkit() -> None:
    preview = module.preview_customer_toolkit_manifest(_manifest())

    assert preview["toolkit_id"] == "acme_tools"
    assert preview["version"] == "1.0.0"
    assert preview["tools"] == [
        {
            "name": "customer_echo",
            "description": "Echo a value.",
            "credential_requirements": [],
            "requires_approval": False,
        }
    ]


@pytest.mark.asyncio
async def test_list_customer_toolkits_paginates_until_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bool, int, int]] = []

    async def fake_list_tools(*, include_system: bool, limit: int, offset: int) -> list[ToolData]:
        calls.append((include_system, limit, offset))
        if offset == 0:
            return [
                ToolData(id="custom-1", name="plain_one", description=None, function_code="def plain_one(): pass"),
                ToolData(id="custom-2", name="plain_two", description=None, function_code="def plain_two(): pass"),
            ]
        if offset == 2:
            return [
                ToolData(
                    id="toolkit-tool",
                    name="customer_echo",
                    description="Echo",
                    function_code="def customer_echo(value: str) -> dict:\n    return {'value': value}\n",
                    tool_type="customer_toolkit",
                    metadata={
                        "origin": "customer_toolkit",
                        "toolkit_id": "acme_tools",
                        "toolkit_name": "Acme Tools",
                        "toolkit_version": "1.0.0",
                        "toolkit_sha256": "abc123",
                        "toolkit_s3_key": "toolkits/acme_tools/1.0.0/abc123.json",
                        "version": 3,
                    },
                )
            ]
        return []

    monkeypatch.setattr(module, "CUSTOMER_TOOLKIT_LIST_PAGE_SIZE", 2)
    monkeypatch.setattr(module.ToolService, "list_tools", fake_list_tools)

    result = await module.list_customer_toolkits()

    assert calls == [(False, 2, 0), (False, 2, 2)]
    assert result == [
        {
            "toolkit_id": "acme_tools",
            "name": "Acme Tools",
            "version": "1.0.0",
            "sha256": "abc123",
            "s3_key": "toolkits/acme_tools/1.0.0/abc123.json",
            "tools": [{"name": "customer_echo", "id": "toolkit-tool", "revision": 3}],
        }
    ]


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda manifest: manifest.update({"toolkit_id": "AcmeTools"}), "toolkit_id must be lowercase"),
        (lambda manifest: manifest["tools"][0].update({"name": " customer_echo"}), "tool name must be"),
        (lambda manifest: manifest["tools"][0].update({"parameters": {}}), "Extra inputs are not permitted"),
        (lambda manifest: manifest["tools"][0].update({"require_approval": "false"}), "valid boolean"),
        (lambda manifest: manifest["tools"][0].update({"execution_timeout": "5"}), "valid number"),
        (lambda manifest: manifest["tools"][0].update({"tags": ["crm", "crm"]}), "tags entries must be unique"),
        (
            lambda manifest: manifest["tools"][0].update({"credential_requirements": ["api_key", "api_key"]}),
            "credential_requirements entries must be unique",
        ),
        (lambda manifest: manifest["tools"][0]["args_schema"].update({"type": "string"}), "type must be 'object'"),
        (
            lambda manifest: manifest["tools"][0]["args_schema"]["properties"].update({"value": "string"}),
            "property 'value' must be an object",
        ),
        (
            lambda manifest: manifest["tools"][0]["args_schema"].update({"required": ["value", "value"]}),
            "required entries must be unique",
        ),
        (
            lambda manifest: manifest["tools"][0].update({"param_descriptions": {"other": "Wrong parameter."}}),
            "param_descriptions includes unknown parameter",
        ),
    ],
)
def test_preview_customer_toolkit_manifest_rejects_non_canonical_contracts(mutate, message: str) -> None:
    manifest = _manifest()
    mutate(manifest)

    with pytest.raises(module.CustomerToolkitError, match=message):
        module.preview_customer_toolkit_manifest(manifest)


@pytest.mark.parametrize(
    ("function_code", "message"),
    [
        ("def customer_echo(value: str) -> dict:\n    import os\n    return {'cwd': os.getcwd()}\n", "not allowed"),
        ("def other_name(value: str) -> dict:\n    return {'value': value}\n", "must define function 'customer_echo'"),
        (
            "def customer_echo(value: str) -> dict:\n    return {'value': value}\n"
            "def another() -> None:\n    return None\n",
            "exactly one top-level function",
        ),
        (
            "def customer_echo(value: str, *extra: str) -> dict:\n    return {'value': value}\n",
            "explicit parameters",
        ),
        (
            "def customer_echo(value: str, /) -> dict:\n    return {'value': value}\n",
            "positional-only parameters",
        ),
        (
            "def customer_echo(blocking: bool) -> dict:\n    return {'blocking': blocking}\n",
            "reserved parameter",
        ),
    ],
)
def test_preview_customer_toolkit_manifest_rejects_unsafe_or_ambiguous_code(
    function_code: str,
    message: str,
) -> None:
    manifest = _manifest()
    manifest["tools"][0]["function_code"] = function_code

    with pytest.raises(module.CustomerToolkitError, match=message):
        module.preview_customer_toolkit_manifest(manifest)


def test_preview_customer_toolkit_manifest_requires_schema_for_public_parameters() -> None:
    manifest = _manifest()
    manifest["tools"][0].pop("args_schema")

    with pytest.raises(module.CustomerToolkitError, match="must declare args_schema"):
        module.preview_customer_toolkit_manifest(manifest)


@pytest.mark.asyncio
async def test_import_customer_toolkit_rejects_malformed_credentials_payload_before_io() -> None:
    with pytest.raises(module.CustomerToolkitError, match="credentials_by_tool must be an object"):
        await module.import_customer_toolkit(
            tenant_id="tenant-a",
            user_id="auth0|user",
            manifest_payload=_manifest(),
            credentials_by_tool=[],
        )


@pytest.mark.asyncio
async def test_import_customer_toolkit_rejects_empty_target_agent_list_before_io() -> None:
    with pytest.raises(module.CustomerToolkitError, match="target_agent_ids cannot be empty"):
        await module.import_customer_toolkit(
            tenant_id="tenant-a",
            user_id="auth0|user",
            manifest_payload=_manifest(),
            target_agent_ids=[],
        )


def test_preview_customer_toolkit_manifest_rejects_schema_signature_mismatch() -> None:
    manifest = _manifest()
    manifest["tools"][0]["args_schema"]["properties"] = {"other": {"type": "string"}}

    with pytest.raises(module.CustomerToolkitError, match="missing parameter"):
        module.preview_customer_toolkit_manifest(manifest)


def test_preview_customer_toolkit_manifest_rejects_missing_required_schema_entries() -> None:
    manifest = _manifest()
    manifest["tools"][0]["args_schema"].pop("required")

    with pytest.raises(module.CustomerToolkitError, match="must mark required parameter"):
        module.preview_customer_toolkit_manifest(manifest)


def test_preview_customer_toolkit_manifest_allows_optional_function_defaults() -> None:
    manifest = _manifest()
    manifest["tools"][0]["function_code"] = (
        "def customer_echo(value: str, suffix: str = '!') -> dict:\n    return {'value': value + suffix}\n"
    )
    manifest["tools"][0]["args_schema"]["properties"]["suffix"] = {"type": "string"}

    preview = module.preview_customer_toolkit_manifest(manifest)

    assert preview["tools"][0]["name"] == "customer_echo"


@pytest.mark.asyncio
async def test_import_customer_toolkit_creates_db_tool_archives_manifest_and_assigns_agent(monkeypatch) -> None:
    s3_uploads: list[dict[str, Any]] = []
    assignments: list[tuple[str, str]] = []
    created_kwargs: dict[str, Any] = {}

    class FakeS3:
        async def upload_bytes(self, content: bytes, file_type: str, *path_parts: str, **kwargs):
            s3_uploads.append(
                {
                    "content": content,
                    "file_type": file_type,
                    "path_parts": path_parts,
                    "kwargs": kwargs,
                }
            )
            return "/".join((file_type, *path_parts))

    class FakeDb(_ToolkitDbSessionMixin):
        def async_session_factory(self):
            return _RecordingAssignmentSession(assignments)

        async def get_agent(self, agent_id: str):
            return SimpleNamespace(id=agent_id) if agent_id == "MainAgent" else None

        async def get_agent_by_name(self, name: str):
            return SimpleNamespace(id="MainAgent") if name == "MainAgent" else None

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str):
            assignments.append((agent_id, tool_name))
            return True

    async def fake_get_database():
        return FakeDb()

    async def fake_get_tool_by_name(_name: str, **_kwargs):
        return None

    async def fake_create_tool(**kwargs):
        created_kwargs.update(kwargs)
        return ToolData(
            id="tool-1",
            name=kwargs["name"],
            description=kwargs["description"],
            function_code=kwargs["function_code"],
            configuration={"secure_execution": True, "sandbox_mode": kwargs["sandbox_mode"]},
            is_system_tool=False,
            tool_type=kwargs["tool_type"],
            metadata={**kwargs["metadata"], "version": 1},
        )

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: FakeS3())
    monkeypatch.setattr(module, "get_database", fake_get_database)
    monkeypatch.setattr(module.ToolService, "get_tool_by_name", fake_get_tool_by_name)
    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    result = await module.import_customer_toolkit(
        tenant_id="tenant-a",
        user_id="auth0|user",
        manifest_payload=_manifest(),
    )

    assert result.toolkit_id == "acme_tools"
    assert result.tools[0].status == "created"
    assert assignments == [("MainAgent", "customer_echo")]
    assert created_kwargs["tool_type"] == "customer_toolkit"
    assert created_kwargs["sandbox_mode"] == "wasm"
    assert created_kwargs["source_type"] == "customer_toolkit"
    assert created_kwargs["metadata"]["origin"] == "customer_toolkit"
    assert created_kwargs["metadata"]["toolkit_id"] == "acme_tools"
    assert s3_uploads[0]["file_type"] == "toolkits"
    assert s3_uploads[0]["path_parts"][0:2] == ("acme_tools", "1.0.0")
    assert s3_uploads[0]["kwargs"]["content_type"] == "application/json"


@pytest.mark.asyncio
async def test_import_customer_toolkit_uses_one_db_transaction_for_all_tool_writes(monkeypatch) -> None:
    manifest = _manifest("first_tool")
    manifest["tools"].append(
        {
            "name": "second_tool",
            "description": "Second tool.",
            "function_code": "def second_tool(value: str) -> dict:\n    return {'value': value}\n",
            "args_schema": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
        }
    )
    created_sessions: list[Any] = []

    class RecordingTransaction:
        entered = False
        exited_exc_type = None

        async def __aenter__(self):
            self.entered = True
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            self.exited_exc_type = exc_type
            return False

    class RecordingSession(_NoopAsyncSession):
        def __init__(self, transaction: RecordingTransaction) -> None:
            self.transaction = transaction

        def begin(self):
            return self.transaction

    transaction = RecordingTransaction()
    session = RecordingSession(transaction)

    class FakeS3:
        async def upload_bytes(self, _content: bytes, file_type: str, *path_parts: str, **_kwargs):
            return "/".join((file_type, *path_parts))

    class FakeDb(_ToolkitDbSessionMixin):
        def async_session_factory(self):
            return session

        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(id="MainAgent")

    async def fake_get_database():
        return FakeDb()

    async def fake_get_tool_by_name(_name: str, **_kwargs):
        return None

    async def fake_create_tool(**kwargs):
        created_sessions.append(kwargs["session"])
        if kwargs["name"] == "second_tool":
            raise RuntimeError("simulated second-tool failure")
        return ToolData(
            id="first-tool-id",
            name=kwargs["name"],
            description=kwargs["description"],
            function_code=kwargs["function_code"],
            is_system_tool=False,
            tool_type=kwargs["tool_type"],
            metadata={**kwargs["metadata"], "version": 1},
        )

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: FakeS3())
    monkeypatch.setattr(module, "get_database", fake_get_database)
    monkeypatch.setattr(module.ToolService, "get_tool_by_name", fake_get_tool_by_name)
    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    with pytest.raises(module.CustomerToolkitError, match="simulated second-tool failure"):
        await module.import_customer_toolkit(
            tenant_id="tenant-a",
            user_id="auth0|user",
            manifest_payload=manifest,
        )

    assert transaction.entered is True
    assert transaction.exited_exc_type is module.CustomerToolkitError
    assert created_sessions == [session, session]


@pytest.mark.asyncio
async def test_imported_customer_toolkit_rehydrates_and_executes_in_wasm(monkeypatch) -> None:
    created_tool_data: ToolData | None = None

    class FakeS3:
        async def upload_bytes(self, _content: bytes, file_type: str, *path_parts: str, **_kwargs):
            return "/".join((file_type, *path_parts))

    class FakeDb(_ToolkitDbSessionMixin):
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(id="MainAgent")

        async def assign_tool_to_agent(self, _agent_id: str, _tool_name: str):
            return True

    async def fake_get_database():
        return FakeDb()

    async def fake_get_tool_by_name(_name: str, **_kwargs):
        return None

    async def fake_create_tool(**kwargs):
        nonlocal created_tool_data
        created_tool_data = ToolData(
            id="runtime-tool",
            name=kwargs["name"],
            description=kwargs["description"],
            function_code=kwargs["function_code"],
            configuration={
                "secure_execution": kwargs["secure_execution"],
                "sandbox_mode": kwargs["sandbox_mode"],
                "args_schema": kwargs["args_schema"],
                "param_descriptions": kwargs["param_descriptions"],
                "execution_timeout": kwargs["execution_timeout"],
                "require_approval": kwargs["require_approval"],
                "auth": kwargs["auth"],
                "supports_async": kwargs["supports_async"],
                "credentials": None,
            },
            is_system_tool=False,
            tool_type=kwargs["tool_type"],
            metadata={**kwargs["metadata"], "version": 1},
        )
        return created_tool_data

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: FakeS3())
    monkeypatch.setattr(module, "get_database", fake_get_database)
    monkeypatch.setattr(module.ToolService, "get_tool_by_name", fake_get_tool_by_name)
    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    await module.import_customer_toolkit(
        tenant_id="tenant-a",
        user_id="auth0|user",
        manifest_payload=_manifest(),
    )

    assert created_tool_data is not None
    runtime_tool = tool_runtime_from_data(created_tool_data)
    result = await runtime_tool._execute_securely({"value": "hello"}, None)  # type: ignore[arg-type]

    assert runtime_tool.sandbox_mode == "wasm"
    assert runtime_tool.persistent_tool_type == "customer_toolkit"
    assert runtime_tool.persistent_metadata["toolkit_id"] == "acme_tools"
    assert result == {"value": "hello"}


@pytest.mark.asyncio
async def test_import_customer_toolkit_rejects_system_tool_collision(monkeypatch) -> None:
    class FakeS3:
        async def upload_bytes(self, _content: bytes, file_type: str, *path_parts: str, **_kwargs):
            return "/".join((file_type, *path_parts))

    class FakeDb(_ToolkitDbSessionMixin):
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(id="MainAgent")

        async def assign_tool_to_agent(self, _agent_id: str, _tool_name: str):
            return True

    async def fake_get_database():
        return FakeDb()

    async def fake_get_tool_by_name(name: str, **_kwargs):
        return ToolData(
            id="system-tool",
            name=name,
            description="System tool",
            function_code="",
            is_system_tool=True,
        )

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: FakeS3())
    monkeypatch.setattr(module, "get_database", fake_get_database)
    monkeypatch.setattr(module.ToolService, "get_tool_by_name", fake_get_tool_by_name)

    with pytest.raises(module.CustomerToolkitError, match="Cannot overwrite system tool"):
        await module.import_customer_toolkit(
            tenant_id="tenant-a",
            user_id="auth0|user",
            manifest_payload=_manifest(),
        )


@pytest.mark.asyncio
async def test_import_customer_toolkit_keeps_credentials_out_of_archived_manifest(monkeypatch) -> None:
    manifest = _manifest("secret_lookup")
    manifest["tools"][0]["credential_requirements"] = ["api_key"]
    manifest["tools"][0]["function_code"] = (
        "def secret_lookup(value: str, credentials: dict) -> dict:\n"
        "    return {'value': value, 'has_key': bool(credentials.get('api_key'))}\n"
    )
    archived_content: list[bytes] = []
    created_kwargs: dict[str, Any] = {}

    class FakeS3:
        async def upload_bytes(self, content: bytes, file_type: str, *path_parts: str, **_kwargs):
            archived_content.append(content)
            return "/".join((file_type, *path_parts))

    class FakeDb(_ToolkitDbSessionMixin):
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(id="MainAgent")

        async def assign_tool_to_agent(self, _agent_id: str, _tool_name: str):
            return True

    async def fake_get_database():
        return FakeDb()

    async def fake_get_tool_by_name(_name: str, **_kwargs):
        return None

    async def fake_create_tool(**kwargs):
        created_kwargs.update(kwargs)
        return ToolData(
            id="secret-tool",
            name=kwargs["name"],
            description=kwargs["description"],
            function_code=kwargs["function_code"],
            is_system_tool=False,
            tool_type=kwargs["tool_type"],
            metadata={**kwargs["metadata"], "version": 1},
        )

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: FakeS3())
    monkeypatch.setattr(module, "get_database", fake_get_database)
    monkeypatch.setattr(module.ToolService, "get_tool_by_name", fake_get_tool_by_name)
    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    await module.import_customer_toolkit(
        tenant_id="tenant-a",
        user_id="auth0|user",
        manifest_payload=manifest,
        credentials_by_tool={"secret_lookup": {"api_key": "secret-value"}},
    )

    assert created_kwargs["credentials"] == {"api_key": "secret-value"}
    assert b"secret-value" not in archived_content[0]


@pytest.mark.asyncio
async def test_import_customer_toolkit_updates_existing_tool_without_clearing_credentials(monkeypatch) -> None:
    manifest = _manifest("secret_lookup")
    manifest["tools"][0]["description"] = "Updated lookup."
    manifest["tools"][0]["credential_requirements"] = ["api_key"]
    manifest["tools"][0]["function_code"] = (
        "def secret_lookup(value: str, credentials: dict) -> dict:\n"
        "    return {'value': value, 'has_key': bool(credentials.get('api_key'))}\n"
    )
    update_kwargs: dict[str, Any] = {}
    assignments: list[tuple[str, str]] = []

    class FakeS3:
        async def upload_bytes(self, _content: bytes, file_type: str, *path_parts: str, **_kwargs):
            return "/".join((file_type, *path_parts))

    class FakeDb(_ToolkitDbSessionMixin):
        def async_session_factory(self):
            return _RecordingAssignmentSession(assignments)

        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(id="MainAgent")

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str):
            assignments.append((agent_id, tool_name))
            return True

    existing = ToolData(
        id="existing-tool",
        name="secret_lookup",
        description="Old lookup.",
        function_code=manifest["tools"][0]["function_code"],
        configuration={"credentials": {"__type": "agentflow.encrypted_tool_credentials.v1", "ciphertext": "kept"}},
        is_system_tool=False,
        tool_type="customer_toolkit",
        metadata={"toolkit_id": "acme_tools", "version": 3},
    )

    async def fake_get_database():
        return FakeDb()

    async def fake_get_tool_by_name(_name: str, **_kwargs):
        return existing

    async def fake_update_tool(tool_id: str, **kwargs):
        update_kwargs.update(kwargs)
        return ToolData(
            id=tool_id,
            name=existing.name,
            description=kwargs["description"],
            function_code=kwargs["function_code"],
            configuration={**existing.configuration, **kwargs["configuration_patch"]},
            is_system_tool=False,
            tool_type="customer_toolkit",
            metadata={**existing.metadata, **kwargs["metadata_patch"], "version": 4},
        )

    async def fail_create_tool(**_kwargs):
        raise AssertionError("existing toolkit tools should be updated, not created")

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: FakeS3())
    monkeypatch.setattr(module, "get_database", fake_get_database)
    monkeypatch.setattr(module.ToolService, "get_tool_by_name", fake_get_tool_by_name)
    monkeypatch.setattr(module.ToolService, "update_tool", fake_update_tool)
    monkeypatch.setattr(module.ToolService, "create_tool", fail_create_tool)

    result = await module.import_customer_toolkit(
        tenant_id="tenant-a",
        user_id="auth0|user",
        manifest_payload=manifest,
    )

    assert result.tools[0].status == "updated"
    assert assignments == [("MainAgent", "secret_lookup")]
    assert "credentials" not in update_kwargs["configuration_patch"]
    assert update_kwargs["configuration_patch"]["credential_requirements"] == ["api_key"]
    assert update_kwargs["metadata_patch"]["toolkit_id"] == "acme_tools"
    assert update_kwargs["metadata_patch"]["imported_by_user_id"] == "auth0|user"


@pytest.mark.asyncio
async def test_import_customer_toolkit_preserves_existing_agent_tool_config(monkeypatch) -> None:
    assignment_configs = {("MainAgent", "customer_echo"): {"requires_approval": True, "timeout_seconds": 30}}
    manifest = _manifest()

    class FakeS3:
        async def upload_bytes(self, _content: bytes, file_type: str, *path_parts: str, **_kwargs):
            return "/".join((file_type, *path_parts))

    class FakeDb(_ToolkitDbSessionMixin):
        def async_session_factory(self):
            return _ConfigPreservingAssignmentSession(assignment_configs)

        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(id="MainAgent")

    existing = ToolData(
        id="existing-tool",
        name="customer_echo",
        description="Old echo.",
        function_code=manifest["tools"][0]["function_code"],
        is_system_tool=False,
        tool_type="customer_toolkit",
        metadata={"toolkit_id": "acme_tools", "version": 1},
    )

    async def fake_get_database():
        return FakeDb()

    async def fake_get_tool_by_name(_name: str, **_kwargs):
        return existing

    async def fake_update_tool(tool_id: str, **kwargs):
        return ToolData(
            id=tool_id,
            name=existing.name,
            description=kwargs["description"],
            function_code=kwargs["function_code"],
            is_system_tool=False,
            tool_type="customer_toolkit",
            metadata={**existing.metadata, **kwargs["metadata_patch"], "version": 2},
        )

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: FakeS3())
    monkeypatch.setattr(module, "get_database", fake_get_database)
    monkeypatch.setattr(module.ToolService, "get_tool_by_name", fake_get_tool_by_name)
    monkeypatch.setattr(module.ToolService, "update_tool", fake_update_tool)

    result = await module.import_customer_toolkit(
        tenant_id="tenant-a",
        user_id="auth0|user",
        manifest_payload=manifest,
    )

    assert result.tools[0].status == "updated"
    assert assignment_configs[("MainAgent", "customer_echo")] == {
        "requires_approval": True,
        "timeout_seconds": 30,
    }


@pytest.mark.asyncio
async def test_import_customer_toolkit_requires_credentials_for_new_tool(monkeypatch) -> None:
    manifest = _manifest("secret_lookup")
    manifest["tools"][0]["credential_requirements"] = ["api_key"]
    manifest["tools"][0]["function_code"] = (
        "def secret_lookup(value: str, credentials: dict) -> dict:\n"
        "    return {'value': value, 'has_key': bool(credentials.get('api_key'))}\n"
    )

    class FakeDb(_ToolkitDbSessionMixin):
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(id="MainAgent")

    async def fake_get_database():
        return FakeDb()

    async def fake_get_tool_by_name(_name: str, **_kwargs):
        return None

    monkeypatch.setattr(module, "get_database", fake_get_database)
    monkeypatch.setattr(module.ToolService, "get_tool_by_name", fake_get_tool_by_name)

    with pytest.raises(module.CustomerToolkitError, match="requires credential"):
        await module.import_customer_toolkit(
            tenant_id="tenant-a",
            user_id="auth0|user",
            manifest_payload=manifest,
        )
