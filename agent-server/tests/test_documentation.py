import asyncio
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

# Add the parent directory to the path so we can import the framework
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from error_handling import ToolError
from framework.documentation import (
    extract_documentation_link,
    get_documentation_content,
    is_local_file,
)
from tools.salesforce.salesforce_metadata import list_metadata


@pytest.mark.asyncio
async def test_extract_documentation_link():
    """Test extracting documentation links from docstrings."""
    # Test with a valid docstring containing a documentation link
    docstring = """
    Lists metadata components of a specific type.

    Args:
        type: The type of metadata to list (e.g., 'ApexClass', 'CustomObject')
        folder: Optional folder name for certain metadata types

    Returns:
        dict: List of metadata components.

    Documentation: tools/salesforce/docs/list_metadata.md
    """
    link = extract_documentation_link(docstring)
    assert link == "tools/salesforce/docs/list_metadata.md"

    # Test with a docstring containing no documentation link
    docstring = """
    Lists metadata components of a specific type.

    Args:
        type: The type of metadata to list (e.g., 'ApexClass', 'CustomObject')
        folder: Optional folder name for certain metadata types

    Returns:
        dict: List of metadata components.
    """
    link = extract_documentation_link(docstring)
    assert link is None

    # Test with a docstring containing multiple links (should raise ValueError)
    docstring = """
    Lists metadata components of a specific type.

    Args:
        type: The type of metadata to list (e.g., 'ApexClass', 'CustomObject')
        folder: Optional folder name for certain metadata types

    Returns:
        dict: List of metadata components.

    Documentation: tools/salesforce/docs/list_metadata.md
    More info: https://example.com/docs
    """
    with pytest.raises(ValueError):
        extract_documentation_link(docstring)


def test_is_local_file():
    """Test determining if a link is a local file or URL."""
    # Test with a local file path
    assert is_local_file("tools/salesforce/docs/list_metadata.md") is True

    # Test with a URL
    assert is_local_file("https://example.com/docs") is False

    # Test with a file URL
    assert is_local_file("file:///path/to/file.md") is False


@pytest.mark.asyncio
async def test_get_documentation_content():
    """Test retrieving documentation content."""
    # Mock the file reading function
    with patch("framework.documentation.get_local_file_content") as mock_read_file:
        mock_read_file.return_value = "# Test Documentation\n\nThis is a test."

        # Test with a local file
        content = await get_documentation_content(
            "tools/salesforce/docs/list_metadata.md"
        )
        assert content == "# Test Documentation\n\nThis is a test."
        mock_read_file.assert_called_once_with("tools/salesforce/docs/list_metadata.md")

    # Mock the URL scraping function
    with patch("framework.documentation.get_url_content") as mock_get_url:
        mock_get_url.return_value = "<html><body><h1>Test Documentation</h1><p>This is a test.</p></body></html>"

        # Test with a URL
        content = await get_documentation_content("https://example.com/docs")
        assert (
            content
            == "<html><body><h1>Test Documentation</h1><p>This is a test.</p></body></html>"
        )
        mock_get_url.assert_called_once_with("https://example.com/docs")


@pytest.mark.asyncio
async def test_tool_error_with_documentation():
    """Test that ToolError includes documentation content when a tool fails."""
    # Mock the validate_token function to raise an exception
    with patch("tools.salesforce.salesforce_metadata.validate_token") as mock_validate:
        mock_validate.side_effect = Exception("Test error")

        # Mock the get_documentation_content function
        with patch("framework.base_tool.get_documentation_content") as mock_get_doc:
            mock_get_doc.return_value = "# Test Documentation\n\nThis is a test."

            # Mock the tool metadata
            mock_metadata = MagicMock()
            mock_metadata.documentation = "tools/salesforce/docs/list_metadata.md"
            list_metadata.__tool_metadata__ = mock_metadata

            try:
                # Call the tool and expect it to raise an exception
                await list_metadata(type="ApexClass")
                pytest.fail("Expected an exception to be raised")
            except Exception as e:
                # Check that the error is a ToolError with documentation content
                assert isinstance(e, ToolError)
                assert (
                    e.documentation_content == "# Test Documentation\n\nThis is a test."
                )
                mock_get_doc.assert_called_once_with(
                    "tools/salesforce/docs/list_metadata.md"
                )


if __name__ == "__main__":
    asyncio.run(pytest.main([__file__]))
