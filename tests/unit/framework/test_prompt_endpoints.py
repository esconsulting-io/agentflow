"""
Unit tests for prompt configuration endpoints.

Tests the endpoint logic for prompt configuration management without requiring
a running server, focusing on request/response validation and error handling.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints.prompts import (
    _get_default_prompt_config,
    _load_config,
    _validate_prompt_config,
    get_prompt_block_details,
    get_prompt_blocks,
    get_prompt_configuration,
    get_prompt_preview,
    get_subagent_prompt_block_details,
    get_subagent_prompt_blocks,
    reset_prompt_configuration,
    save_prompt_configuration,
)
from app.endpoints.shared import (
    PromptBlocksResponse,
    PromptConfigurationRequest,
    PromptConfigurationResponse,
)
from framework.models.enums import ExecutionType
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.runtime_blocks import RuntimePromptBlockGroups

pytestmark = [
    pytest.mark.mock_only,
    pytest.mark.smoke,
    pytest.mark.sub_agents,
    pytest.mark.unit,
]


class TestPromptConfigurationEndpoints:
    """Test prompt configuration endpoint functionality."""

    @pytest.fixture(autouse=True)
    def mock_prompt_block_overrides(self, monkeypatch):
        monkeypatch.setattr(
            "app.endpoints.prompts._load_prompt_block_overrides",
            AsyncMock(return_value={}),
        )

    @pytest.fixture
    def mock_agent(self):
        agent = AsyncMock()
        agent.name = "TestAgent"
        agent.role = ExecutionType.AGENT
        agent._db_agent_id = "agent123"
        agent.get_sub_agent.return_value = None
        agent.resolve_selected_tool_names = Mock(return_value=set())
        return agent

    @pytest.fixture
    def mock_sub_agent(self):
        sub_agent = Mock()
        sub_agent.name = "TestSubAgent"
        sub_agent.role = ExecutionType.SUB_AGENT
        sub_agent._db_agent_id = "subagent123"
        sub_agent.resolve_selected_tool_names = Mock(return_value=set())
        return sub_agent

    @pytest.fixture
    def sample_blocks_data(self):
        return {
            "blocks": [
                {
                    "id": "role",
                    "name": "Agent Role",
                    "category": "core",
                    "type": "static",
                    "description": "Basic role",
                    "tags": ["core"],
                    "priority": 1000,
                    "enabled": True,
                    "configurable": False,
                    "preview": "You are an AI assistant...",
                },
                {
                    "id": "ui",
                    "name": "UI Formatting",
                    "category": "capabilities",
                    "type": "static",
                    "description": "UI formatting instructions",
                    "tags": ["ui"],
                    "priority": 500,
                    "enabled": True,
                    "configurable": False,
                    "preview": "Use XML tags for formatting...",
                },
            ],
            "static_block_ids": ["role", "ui"],
            "dynamic_block_ids": ["catalog_context"],
            "available_categories": ["core", "capabilities"],
        }

    @pytest.fixture
    def sample_configuration_request(self):
        return PromptConfigurationRequest(
            static_block_ids=["role", "ui"],
            dynamic_block_ids=["catalog_context"],
            custom_instructions="Test instructions",
        )

    def test_get_default_prompt_config(self):
        with (
            patch(
                "app.endpoints.prompts.get_agent_blocks_with_overrides",
                return_value=["role", "background", "ui", "planning", "datetime"],
            ) as mock_get_static,
            patch(
                "app.endpoints.prompts.get_default_dynamic_block_ids", return_value=["catalog_context"]
            ) as mock_get_dynamic,
        ):
            result = _get_default_prompt_config("TestAgent")

            assert result == {
                "static_block_ids": ["role", "background", "ui", "planning", "datetime"],
                "dynamic_block_ids": ["catalog_context"],
            }
            mock_get_static.assert_called_once_with(
                "TestAgent",
                role=None,
                prompt_block_overrides=None,
            )
            mock_get_dynamic.assert_called_once_with(
                "TestAgent",
                role=None,
                prompt_block_overrides=None,
            )

    def test_get_default_prompt_config_rejects_malformed_defaults(self):
        with (
            patch("app.endpoints.prompts.get_agent_blocks_with_overrides", return_value="role"),
            patch("app.endpoints.prompts.get_default_dynamic_block_ids", return_value=["catalog_context"]),
            pytest.raises(ValueError, match="static_block_ids must be a list"),
        ):
            _get_default_prompt_config("TestAgent")

    @pytest.mark.parametrize(
        ("static_block_ids", "dynamic_block_ids", "message"),
        [
            (
                [" role "],
                ["catalog_context"],
                "static_block_ids at index 0 cannot contain leading or trailing whitespace",
            ),
            (["role"], ["catalog_context", "catalog_context"], "duplicate dynamic_block_ids value 'catalog_context'"),
        ],
    )
    def test_prompt_configuration_response_rejects_malformed_block_ids(
        self,
        static_block_ids: list[str],
        dynamic_block_ids: list[str],
        message: str,
    ):
        with pytest.raises(ValidationError, match=message):
            PromptConfigurationResponse(
                agent_name="TestAgent",
                static_block_ids=static_block_ids,
                dynamic_block_ids=dynamic_block_ids,
            )

    @pytest.mark.asyncio
    async def test_load_config_no_saved(self):
        """_load_config returns defaults when settings service has nothing saved."""
        mock_user = Mock()
        mock_user.user_id = "user_123"

        mock_prompt_config_svc = AsyncMock()
        mock_prompt_config_svc.get_effective_prompt_config.return_value = None

        with (
            patch("app.endpoints.prompts.get_prompt_config_service", return_value=mock_prompt_config_svc),
            patch("app.endpoints.prompts._load_prompt_block_overrides", new=AsyncMock(return_value={})),
            patch(
                "app.endpoints.prompts._get_default_prompt_config",
                return_value={"static_block_ids": ["role", "background"], "dynamic_block_ids": []},
            ),
        ):
            result = await _load_config("agent123", "TestAgent", mock_user)

            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"
            assert result.static_block_ids == ["role", "background"]
            assert result.dynamic_block_ids == []

    @pytest.mark.asyncio
    async def test_load_config_with_saved(self):
        """_load_config returns saved config from settings service."""
        mock_user = Mock()
        mock_user.user_id = "user_123"

        mock_prompt_config_svc = AsyncMock()
        mock_prompt_config_svc.get_effective_prompt_config.return_value = {
            "static_block_ids": ["role", "ui"],
            "dynamic_block_ids": ["catalog_context"],
            "custom_instructions": "Saved instructions",
            "last_updated": "2024-01-15T10:30:00Z",
        }

        with (
            patch("app.endpoints.prompts.get_prompt_config_service", return_value=mock_prompt_config_svc),
            patch("app.endpoints.prompts._load_prompt_block_overrides", new=AsyncMock(return_value={})),
            patch(
                "app.endpoints.prompts.list_prompt_blocks",
                return_value=[
                    SimpleNamespace(id="role", block_type="static"),
                    SimpleNamespace(id="ui", block_type="static"),
                ],
            ),
            patch("app.endpoints.prompts.get_configurable_dynamic_block_ids", return_value=["catalog_context"]),
        ):
            result = await _load_config("agent123", "TestAgent", mock_user)

            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"
            assert result.static_block_ids == ["role", "ui"]
            assert result.dynamic_block_ids == ["catalog_context"]
            assert result.custom_instructions == "Saved instructions"

    @pytest.mark.asyncio
    async def test_load_config_omits_saved_blocks_missing_from_current_catalog(self):
        mock_user = Mock()
        mock_user.user_id = "user_123"

        mock_prompt_config_svc = AsyncMock()
        mock_prompt_config_svc.get_effective_prompt_config.return_value = {
            "static_block_ids": ["role", "old_role"],
            "dynamic_block_ids": ["catalog_context", "old_context"],
            "custom_instructions": "Saved instructions",
            "last_updated": "2024-01-15T10:30:00Z",
        }

        with (
            patch("app.endpoints.prompts.get_prompt_config_service", return_value=mock_prompt_config_svc),
            patch("app.endpoints.prompts._load_prompt_block_overrides", new=AsyncMock(return_value={})),
            patch(
                "app.endpoints.prompts.list_prompt_blocks",
                return_value=[SimpleNamespace(id="role", block_type="static")],
            ),
            patch("app.endpoints.prompts.get_configurable_dynamic_block_ids", return_value=["catalog_context"]),
        ):
            result = await _load_config("agent123", "TestAgent", mock_user)

        assert result.static_block_ids == ["role"]
        assert result.dynamic_block_ids == ["catalog_context"]
        assert result.custom_instructions == "Saved instructions"

    @pytest.mark.asyncio
    async def test_load_config_rejects_malformed_saved_config(self):
        mock_user = Mock()
        mock_user.user_id = "user_123"

        mock_prompt_config_svc = AsyncMock()
        mock_prompt_config_svc.get_effective_prompt_config.return_value = {
            "static_block_ids": "role",
            "dynamic_block_ids": ["catalog_context"],
            "custom_instructions": "Saved instructions",
            "last_updated": "2024-01-15T10:30:00Z",
        }

        with (
            patch("app.endpoints.prompts.get_prompt_config_service", return_value=mock_prompt_config_svc),
            patch("app.endpoints.prompts._load_prompt_block_overrides", new=AsyncMock(return_value={})),
            pytest.raises(PromptBlockContractError, match="static_block_ids must be a list"),
        ):
            await _load_config("agent123", "TestAgent", mock_user)

    def test_validate_prompt_config_success(self, sample_configuration_request):
        with patch("app.endpoints.prompts.validate_prompt_configuration") as mock_validate:
            mock_validate.return_value = {"valid": True, "errors": [], "warnings": []}

            result = _validate_prompt_config("TestAgent", sample_configuration_request)

            assert result is None

    def test_validate_prompt_config_validation_failure(self, sample_configuration_request):
        with patch("app.endpoints.prompts.validate_prompt_configuration") as mock_validate:
            mock_validate.return_value = {
                "valid": False,
                "errors": ["Missing required block"],
                "warnings": [],
            }

            with pytest.raises(HTTPException) as exc_info:
                _validate_prompt_config("TestAgent", sample_configuration_request)

            assert exc_info.value.status_code == 400
            assert "Missing required block" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_get_prompt_blocks_success(self, mock_agent, sample_blocks_data):
        with (
            patch("app.endpoints.prompts.get_agent_by_id") as mock_get_agent,
            patch("app.endpoints.prompts.list_prompt_blocks") as mock_list_blocks,
            patch("app.endpoints.prompts._load_prompt_block_overrides", new=AsyncMock(return_value={})),
            patch("app.endpoints.prompts._get_default_prompt_config") as mock_get_defaults,
        ):
            mock_get_agent.return_value = mock_agent

            mock_blocks = [Mock() for _ in sample_blocks_data["blocks"]]
            for i, block in enumerate(mock_blocks):
                block.dict.return_value = sample_blocks_data["blocks"][i]
                block.category = sample_blocks_data["blocks"][i]["category"]

            mock_list_blocks.return_value = mock_blocks
            mock_get_defaults.return_value = {"static_block_ids": ["role"], "dynamic_block_ids": ["catalog_context"]}

            result = await get_prompt_blocks("agent123")

            assert isinstance(result, PromptBlocksResponse)
            assert len(result.blocks) == 2
            assert result.static_block_ids == ["role"]
            assert result.dynamic_block_ids == ["catalog_context"]
            assert "core" in result.available_categories
            assert "capabilities" in result.available_categories

    @pytest.mark.asyncio
    async def test_get_prompt_block_details_uses_dynamic_overrides(self, mock_agent):
        prompt_block_overrides = {"available_skills": {"description": "DB override"}}

        with (
            patch("app.endpoints.prompts.get_agent_by_id", return_value=mock_agent),
            patch("app.endpoints.prompts._load_prompt_block_overrides", return_value=prompt_block_overrides),
            patch("app.endpoints.prompts.get_block_details", return_value={"id": "available_skills"}) as mock_details,
        ):
            result = await get_prompt_block_details("agent123", "available_skills")

        assert result == {"id": "available_skills"}
        mock_details.assert_called_once_with(
            "available_skills",
            "TestAgent",
            role=ExecutionType.AGENT,
            prompt_block_overrides=prompt_block_overrides,
        )

    @pytest.mark.asyncio
    async def test_get_subagent_prompt_block_details_uses_dynamic_overrides(self, mock_agent, mock_sub_agent):
        prompt_block_overrides = {"available_skills": {"description": "DB override"}}

        with (
            patch("app.endpoints.prompts.get_agent_by_id", return_value=mock_agent),
            patch("app.endpoints.prompts.require_sub_agent", return_value=mock_sub_agent),
            patch("app.endpoints.prompts._load_prompt_block_overrides", return_value=prompt_block_overrides),
            patch("app.endpoints.prompts.get_block_details", return_value={"id": "available_skills"}) as mock_details,
        ):
            result = await get_subagent_prompt_block_details("agent123", "subagent123", "available_skills")

        assert result == {"id": "available_skills"}
        mock_details.assert_called_once_with(
            "available_skills",
            "TestSubAgent",
            role=ExecutionType.SUB_AGENT,
            prompt_block_overrides=prompt_block_overrides,
        )

    @pytest.mark.asyncio
    async def test_get_prompt_configuration_success(self, mock_agent):
        with (
            patch("app.endpoints.prompts.get_agent_by_id") as mock_get_agent,
            patch("app.endpoints.prompts._load_config") as mock_load_config,
        ):
            mock_get_agent.return_value = mock_agent
            mock_response = PromptConfigurationResponse(
                agent_name="TestAgent",
                static_block_ids=["role", "background"],
                dynamic_block_ids=[],
                custom_instructions=None,
                last_updated=None,
            )
            mock_load_config.return_value = mock_response

            result = await get_prompt_configuration("agent123")

            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"

    @pytest.mark.asyncio
    async def test_save_prompt_configuration_success(self, mock_agent, sample_configuration_request):
        with (
            patch("app.endpoints.prompts.get_agent_by_id") as mock_get_agent,
            patch("app.endpoints.prompts._save_and_persist") as mock_save,
        ):
            mock_get_agent.return_value = mock_agent
            mock_response = PromptConfigurationResponse(
                agent_name="TestAgent",
                static_block_ids=["role", "ui"],
                dynamic_block_ids=["catalog_context"],
                custom_instructions="Test instructions",
                last_updated="2024-01-15T10:30:00Z",
            )
            mock_save.return_value = mock_response

            result = await save_prompt_configuration("agent123", sample_configuration_request)

            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"

    @pytest.mark.asyncio
    async def test_get_prompt_preview_success(self, mock_agent, sample_configuration_request):
        with (
            patch("app.endpoints.prompts.get_agent_by_id") as mock_get_agent,
            patch("app.endpoints.prompts.load_db_prompt_blocks", new_callable=AsyncMock) as mock_load_rows,
            patch("app.endpoints.prompts.validate_prompt_configuration") as mock_validate,
            patch("app.endpoints.prompts.build_static_prompt_preview") as mock_build_preview,
            patch("app.endpoints.prompts.build_registered_prompt_blocks", new_callable=AsyncMock) as mock_build_dynamic,
            patch("app.endpoints.prompts.route_registered_prompt_blocks") as mock_route_dynamic,
            patch("app.endpoints.prompts.litellm.token_counter", return_value=175),
        ):
            mock_get_agent.return_value = mock_agent
            mock_load_rows.return_value = []
            mock_validate.return_value = {"valid": True, "errors": [], "warnings": []}
            mock_preview_data = {
                "preview": "Preview text...",
                "full_prompt": "Full prompt text...",
                "blocks_used": ["role", "ui"],
                "estimated_tokens": 150,
                "metadata": {"total_blocks": 2},
                "dynamic_analysis": {
                    "dynamic_sections": {},
                    "static_sections": {"role": {"type": "static"}, "ui": {"type": "static"}},
                    "summary": {
                        "total_dynamic_sections": 0,
                        "total_static_sections": 2,
                    },
                },
            }
            mock_build_preview.return_value = mock_preview_data
            mock_build_dynamic.return_value = ({"catalog_context": "<catalog_context>Catalog</catalog_context>"}, [])
            mock_route_dynamic.return_value = RuntimePromptBlockGroups(
                system_blocks=[(5, "catalog_context", "<catalog_context>Catalog</catalog_context>")]
            )

            result = await get_prompt_preview("agent123", sample_configuration_request)

            mock_load_rows.assert_awaited_once_with("TestAgent", include_disabled=True)
            mock_validate.assert_called_once()
            mock_build_dynamic.assert_awaited_once()
            assert mock_build_dynamic.await_args.kwargs["db_prompt_blocks"] == []
            assert result["preview"] == "Preview text..."
            assert result["full_prompt"] == "Full prompt text...\n\n<catalog_context>Catalog</catalog_context>"
            assert result["blocks_used"] == ["role", "ui", "catalog_context"]
            assert result["estimated_tokens"] == 175
            assert result["dynamic_analysis"]["dynamic_sections"] == {"catalog_context": {"type": "dynamic"}}
            assert result["dynamic_analysis"]["runtime_sections"] == {
                "system": ["catalog_context"],
                "user_prefix": [],
                "user_reminder": [],
            }

    @pytest.mark.asyncio
    async def test_get_prompt_preview_binds_tools_without_database_agent_id(
        self, mock_agent, sample_configuration_request
    ):
        mock_agent._db_agent_id = None
        with (
            patch("app.endpoints.prompts.get_agent_by_id", return_value=mock_agent),
            patch("app.endpoints.prompts.set_tools") as mock_set_tools,
            patch(
                "app.endpoints.prompts._build_prompt_preview",
                new_callable=AsyncMock,
                return_value={"preview": "Preview text..."},
            ),
        ):
            result = await get_prompt_preview("agent123", sample_configuration_request)

        mock_set_tools.assert_called_once_with(set())
        assert result == {"preview": "Preview text..."}

    @pytest.mark.asyncio
    async def test_get_prompt_preview_keeps_user_dynamic_blocks_out_of_system_prompt(
        self, mock_agent, sample_configuration_request
    ):
        with (
            patch("app.endpoints.prompts.get_agent_by_id", return_value=mock_agent),
            patch("app.endpoints.prompts.load_db_prompt_blocks", new_callable=AsyncMock) as mock_load_rows,
            patch("app.endpoints.prompts.validate_prompt_configuration", return_value={"valid": True, "errors": []}),
            patch("app.endpoints.prompts.build_static_prompt_preview") as mock_build_preview,
            patch("app.endpoints.prompts.build_registered_prompt_blocks", new_callable=AsyncMock) as mock_build_dynamic,
            patch("app.endpoints.prompts.route_registered_prompt_blocks") as mock_route_dynamic,
            patch("app.endpoints.prompts.litellm.token_counter", return_value=175) as mock_token_counter,
        ):
            mock_load_rows.return_value = []
            mock_build_preview.return_value = {
                "preview": "Preview text...",
                "full_prompt": "Full prompt text...",
                "blocks_used": ["role", "ui"],
                "estimated_tokens": 150,
                "metadata": {"total_blocks": 2},
                "dynamic_analysis": {
                    "dynamic_sections": {},
                    "static_sections": {"role": {"type": "static"}, "ui": {"type": "static"}},
                    "summary": {"total_dynamic_sections": 0, "total_static_sections": 2},
                },
            }
            mock_build_dynamic.return_value = ({"turn_context": "<turn_context>User scoped</turn_context>"}, [])
            mock_route_dynamic.return_value = RuntimePromptBlockGroups(
                user_prefix_blocks=[(5, "turn_context", "<turn_context>User scoped</turn_context>")]
            )

            result = await get_prompt_preview("agent123", sample_configuration_request)

        assert result["full_prompt"] == "Full prompt text..."
        assert result["blocks_used"] == ["role", "ui", "turn_context"]
        assert result["dynamic_analysis"]["runtime_sections"] == {
            "system": [],
            "user_prefix": ["turn_context"],
            "user_reminder": [],
        }
        assert mock_token_counter.call_args.kwargs["messages"] == [
            {"role": "system", "content": "Full prompt text..."},
            {"role": "user", "content": "<turn_context>User scoped</turn_context>"},
        ]

    @pytest.mark.asyncio
    async def test_subagent_prompt_blocks_success(self, mock_agent, mock_sub_agent, sample_blocks_data):
        with (
            patch("app.endpoints.prompts.get_agent_by_id") as mock_get_agent,
            patch("app.endpoints.prompts.list_prompt_blocks") as mock_list_blocks,
            patch("app.endpoints.prompts._get_default_prompt_config") as mock_get_defaults,
            patch("app.endpoints.prompts.require_sub_agent") as mock_require_sub_agent,
        ):
            mock_get_agent.return_value = mock_agent
            mock_require_sub_agent.return_value = mock_sub_agent

            mock_blocks = [Mock() for _ in sample_blocks_data["blocks"]]
            for i, block in enumerate(mock_blocks):
                block.dict.return_value = sample_blocks_data["blocks"][i]
                block.category = sample_blocks_data["blocks"][i]["category"]

            mock_list_blocks.return_value = mock_blocks
            mock_get_defaults.return_value = {"static_block_ids": ["role", "ui"], "dynamic_block_ids": []}

            result = await get_subagent_prompt_blocks("agent123", "subagent456")

            assert isinstance(result, PromptBlocksResponse)
            assert len(result.blocks) == 2
            mock_require_sub_agent.assert_awaited_once_with(mock_agent, "subagent456")

    @pytest.mark.asyncio
    async def test_subagent_not_found(self, mock_agent):
        with (
            patch("app.endpoints.prompts.get_agent_by_id") as mock_get_agent,
            patch("app.endpoints.prompts.require_sub_agent") as mock_require_sub_agent,
        ):
            mock_get_agent.return_value = mock_agent
            mock_require_sub_agent.side_effect = HTTPException(
                status_code=404,
                detail="Sub-agent 'nonexistent' not found",
            )

            with pytest.raises(HTTPException) as exc_info:
                await get_subagent_prompt_blocks("agent123", "nonexistent")

            assert exc_info.value.status_code == 404
            assert "Sub-agent 'nonexistent' not found" in str(exc_info.value.detail)

    @pytest.mark.asyncio
    async def test_endpoint_error_handling(self, sample_configuration_request):  # noqa: ARG002
        with patch("app.endpoints.prompts.get_agent_by_id") as mock_get_agent:
            mock_get_agent.side_effect = Exception("Test error")

            with pytest.raises(Exception) as exc_info:
                await get_prompt_configuration("agent123")

            assert "Test error" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_reset_prompt_configuration(self, mock_agent):
        with (
            patch("app.endpoints.prompts.get_agent_by_id") as mock_get_agent,
            patch("app.endpoints.prompts._reset_config") as mock_reset,
            patch("app.endpoints.prompts._load_config") as mock_load,
            patch("app.endpoints.prompts.logger.info") as mock_log,
        ):
            mock_get_agent.return_value = mock_agent
            mock_reset.return_value = None
            mock_load.return_value = PromptConfigurationResponse(
                agent_name="TestAgent",
                static_block_ids=["role", "background"],
                dynamic_block_ids=[],
                custom_instructions=None,
                last_updated=None,
            )

            mock_user = Mock()
            mock_user.user_id = "user_123"
            mock_user.tenant_name = "tenant-a"
            result = await reset_prompt_configuration("agent123", current_user=mock_user)

            assert isinstance(result, PromptConfigurationResponse)
            assert result.agent_name == "TestAgent"
            assert result.static_block_ids == ["role", "background"]
            assert result.dynamic_block_ids == []
            mock_log.assert_called_once_with(
                "Prompt configuration reset",
                event="prompt_configuration.reset",
                data={
                    "agent_id": "agent123",
                    "agent_name": "TestAgent",
                    "config_key": "agent123",
                    "tenant_id": "tenant-a",
                    "user_id": "user_123",
                },
            )
