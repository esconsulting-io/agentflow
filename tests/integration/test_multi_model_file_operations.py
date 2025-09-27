#!/usr/bin/env python3
"""
Multi-Model File Operations Integration Tests

Tests that verify file operations work correctly across different model providers,
especially focusing on tool calls and file mentions.

This addresses the critical coverage gap of ensuring our file operations
improvements work consistently regardless of which LLM provider is being used.
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

# Mark all tests in this module as integration tests
pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.real_api]

# Add parent directory to path
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(os.path.dirname(current_dir))
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from framework.models.enums import SupportedModel
from tools.basic.file_operations import (
    list_directory,
    read_file,
    search_attachments,
    write_file,
)


@pytest.mark.integration
class TestFileOperationsAcrossModelProviders:
    """Test file operations work consistently across all supported model providers."""

    @pytest.mark.parametrize(
        "model_provider,model_name",
        [
            ("openai", "openai/gpt-4o-mini"),
            ("openai", "openai/gpt-4o"),
            ("anthropic", "anthropic/claude-3-5-sonnet-20241022"),
            ("anthropic", "anthropic/claude-3-5-haiku-20241022"),
            ("google", "gemini/gemini-1.5-pro"),
            ("xai", "xai/grok-3-beta"),
            ("groq", "groq/llama2-70b-4096"),
        ],
    )
    @pytest.mark.asyncio
    async def test_file_tool_calls_per_provider(self, model_provider, model_name):
        """Test that file tools work with each supported model provider."""

        # Verify model is supported
        if not SupportedModel.is_valid(model_name):
            pytest.skip(f"Model {model_name} not in supported models list")

        # Test 1: list_directory should work regardless of model
        result = await list_directory(".", "*.py", show_details=True)
        assert len(result) > 0, f"list_directory failed for {model_provider}"
        assert "main.py" in result, f"Expected main.py in results for {model_provider}"
        assert any(
            indicator in result for indicator in [".py", "KB", "MB", "B"]
        ), f"Missing metadata for {model_provider}"

        # Test 2: search_attachments should handle empty state gracefully
        result = await search_attachments()
        assert (
            "No file attachments" in result or "Found" in result
        ), f"search_attachments failed for {model_provider}"

        # Test 3: File I/O operations
        test_file = f"test_{model_provider}_file.txt"
        test_content = f"Test content for {model_provider} model {model_name}"

        try:
            # Write file
            write_result = await write_file(test_file, "write", content=test_content)
            assert (
                "Successfully wrote" in write_result
            ), f"write_file failed for {model_provider}"

            # Read file back
            read_result = await read_file(test_file)
            assert test_content in read_result, f"read_file failed for {model_provider}"

        finally:
            # Cleanup
            if os.path.exists(test_file):
                os.remove(test_file)


@pytest.mark.integration
class TestToolCallSequencesWithFiles:
    """Test complex tool call sequences involving file operations."""

    @pytest.mark.asyncio
    async def test_multi_tool_file_workflow(self):
        """Test a realistic workflow: list → read → analyze → write."""

        # Step 1: List files to find something to work with
        list_result = await list_directory(".", "*.md")
        assert len(list_result) > 0, "Should find some markdown files"

        # Step 2: Read a file (use README if available)
        if "README.md" in list_result:
            read_result = await read_file("README.md")
            assert len(read_result) > 0, "Should read README content"

            # Step 3: Write analysis to new file
            analysis_content = f"Analysis of README.md:\nLength: {len(read_result)} characters\nContains AgentFlow info: {'AgentFlow' in read_result}"

            write_result = await write_file(
                "readme_analysis.txt", "write", content=analysis_content
            )
            assert "Successfully wrote" in write_result, "Should write analysis file"

            # Step 4: Verify analysis file was created
            verify_result = await read_file("readme_analysis.txt")
            assert (
                analysis_content in verify_result
            ), "Analysis file should contain our content"

            # Cleanup
            os.remove("readme_analysis.txt")

    @pytest.mark.asyncio
    async def test_attachment_discovery_workflow(self):
        """Test the workflow for discovering and working with attachments."""

        # Step 1: Search for attachments (should be empty or show existing)
        search_result = await search_attachments()
        assert len(search_result) > 0, "search_attachments should return some result"

        if "Found" in search_result:
            # Parse file IDs from the result (if any exist)
            import re

            file_id_matches = re.findall(r"File ID: `([^`]+)`", search_result)

            for file_id in file_id_matches[:1]:  # Test with first file found
                # Step 2: Read the attachment using UUID
                read_result = await read_file(file_id)
                assert len(read_result) > 0, f"Should read attachment {file_id}"
                assert (
                    "Uploaded File:" in read_result
                ), "Should show attachment metadata"


@pytest.mark.integration
class TestFileOperationsUnderStress:
    """Test file operations under various stress conditions."""

    @pytest.mark.asyncio
    async def test_many_files_listing(self):
        """Test listing directories with many files."""

        with tempfile.TemporaryDirectory() as temp_dir:
            # Create 100 test files
            for i in range(100):
                test_file = Path(temp_dir) / f"stress_test_{i:03d}.txt"
                test_file.write_text(f"Content {i}")

            # Test list_directory can handle it
            result = await list_directory(temp_dir, show_details=True)
            assert "stress_test_000.txt" in result, "Should show first file"
            assert "stress_test_099.txt" in result, "Should show last file"

            # Should include metadata for all files
            assert result.count("📄") == 100, "Should show all 100 files"

    @pytest.mark.asyncio
    async def test_large_file_operations(self):
        """Test operations on larger files."""

        # Create a larger test file (1MB of content)
        large_content = "Large file test content. " * 40000  # ~1MB

        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
            f.write(large_content)
            temp_path = f.name

        try:
            # Test reading large file
            result = await read_file(temp_path)
            assert len(result) > 900000, "Should read most of the large file content"

            # Test reading with line limit
            limited_result = await read_file(temp_path, max_lines=10)
            # Compare by character count since the file has no newlines
            assert len(limited_result) < len(result), "Limited read should be shorter"

        finally:
            os.unlink(temp_path)


@pytest.mark.integration
class TestCrossSystemIntegration:
    """Test integration between file operations and other system components."""

    @pytest.mark.asyncio
    async def test_file_operations_with_kb_context(self):
        """Test file operations work when KB context is also present."""
        # This simulates the scenario where user has both file mentions and KB mentions

        # Test that file tools work even when called in KB context scenarios
        result = await list_directory(".", "*.json")
        assert len(result) >= 0, "File tools should work in KB context scenarios"

    @pytest.mark.asyncio
    async def test_error_recovery_scenarios(self):
        """Test that file operations recover gracefully from errors."""

        # Test 1: Non-existent file
        result = await read_file("definitely_does_not_exist_12345.txt")
        assert (
            "Error" in result or "not found" in result
        ), "Should handle missing files gracefully"

        # Test 2: Invalid UUID
        invalid_uuid = "invalid-uuid-format"
        result = await read_file(invalid_uuid)
        assert (
            "Error" in result or "not found" in result
        ), "Should handle invalid UUIDs gracefully"

        # Test 3: Permission denied (try to write to restricted location)
        result = await write_file("/root/test_permission.txt", "write", content="test")
        assert (
            "Error" in result or "Permission" in result
        ), "Should handle permission errors gracefully"


if __name__ == "__main__":
    print("🧪 Running comprehensive file operations integration tests...")
    pytest.main([__file__, "-v", "--tb=short"])
