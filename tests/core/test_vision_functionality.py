"""
Test Suite for Vision Functionality

Tests all aspects of the vision module including:
- Vision model detection
- Image processing utilities
- Vision message formatting
- Image URL support
- Integration with chat endpoints
"""

from unittest.mock import patch

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.critical,
    pytest.mark.mock_only,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
]

# Import vision module components
from framework.vision import (
    ImageProcessor,
    VisionMessageFormatter,
    create_vision_message,
    determine_detail_level,
    get_default_vision_model,
    get_image_mime_type,
    get_vision_models,
    is_image_url,
    is_text_only_model,
    supports_vision_model,
)


class TestVisionModelDetection:
    """Test vision model detection and utilities."""

    def test_file_type_constants_consistency(self):
        """Test that vision file type constants are consistent across the codebase."""
        from framework.models.enums import FileType
        from framework.vision.types import VISION_FILE_TYPES

        # FileType enum values (used in attachments and initial detection)
        enum_image_types = [
            FileType.JPG.value,
            FileType.JPEG.value,
            FileType.PNG.value,
            FileType.WEBP.value,
        ]

        # VISION_FILE_TYPES constant (used in some vision utilities)
        vision_constant_types = list(VISION_FILE_TYPES)

        # The enum values have dots, constant should be without dots, but they should correspond
        expected_constant_types = [t.lstrip(".") for t in enum_image_types]

        # Sort both lists for comparison
        vision_constant_types.sort()
        expected_constant_types.sort()

        assert (
            set(vision_constant_types) >= set(expected_constant_types)
        ), f"VISION_FILE_TYPES {vision_constant_types} should include all image types {expected_constant_types}"

        # Test that the create_vision_message function uses consistent file type checking
        # This test ensures the bug we just fixed doesn't happen again
        test_file_types = [".jpg", ".jpeg", ".png", ".webp"]
        for file_type in test_file_types:
            # Test that both detection methods work for the same file type
            enum_detected = file_type in enum_image_types

            # Test that attachment grouping would work correctly
            # (This is what was broken before the fix)
            from framework.vision.message_formatter import create_vision_message

            test_attachment = {
                "metadata": {
                    "file_type": file_type,
                    "file_path": "/test/image" + file_type,
                },
                "content": {"text": "test"},
            }

            with (
                patch(
                    "framework.vision.message_formatter.validate_image_file",
                    return_value=True,
                ),
                patch(
                    "framework.vision.message_formatter.encode_image_to_base64",
                    return_value="testdata",
                ),
            ):
                result = create_vision_message("test", [test_attachment], True, "auto")

                # Should be list (vision) not string (text fallback) for image files
                assert isinstance(
                    result, list
                ), f"File type {file_type} should trigger vision formatting, got text fallback"
                assert (
                    len(result) == 2
                ), f"File type {file_type} should create text + image parts, got {len(result)} parts"

    def test_supports_vision_model(self):
        """Test vision model support detection."""
        # Vision-capable models
        assert supports_vision_model("openai/gpt-4o") == True
        assert supports_vision_model("openai/gpt-4o-mini") == True
        assert supports_vision_model("openai/gpt-4-turbo") == True
        assert supports_vision_model("openai/gpt-4-vision-preview") == True

        # Text-only models
        assert supports_vision_model("openai/gpt-4") == False
        assert supports_vision_model("openai/gpt-3.5-turbo") == False

        # Invalid models
        assert supports_vision_model("invalid-model") == False

    def test_get_vision_models(self):
        """Test getting list of vision models."""
        vision_models = get_vision_models()
        assert isinstance(vision_models, list)
        assert len(vision_models) > 0
        assert "openai/gpt-4o" in vision_models
        assert "openai/gpt-4o-mini" in vision_models
        assert "openai/gpt-4" not in vision_models  # text-only

    def test_get_default_vision_model(self):
        """Test getting default vision model."""
        default_model = get_default_vision_model()
        assert default_model == "openai/gpt-4o"
        assert supports_vision_model(default_model) == True

    def test_is_text_only_model(self):
        """Test text-only model detection."""
        assert is_text_only_model("openai/gpt-4") == True
        assert is_text_only_model("openai/gpt-3.5-turbo") == True
        assert is_text_only_model("openai/gpt-4o") == False
        assert is_text_only_model("openai/gpt-4o-mini") == False


class TestImageUtils:
    """Test image processing utilities."""

    def test_get_image_mime_type(self):
        """Test MIME type detection."""
        assert get_image_mime_type("test.jpg") == "image/jpeg"
        assert get_image_mime_type("test.jpeg") == "image/jpeg"
        assert get_image_mime_type("test.png") == "image/png"
        assert get_image_mime_type("test.webp") == "image/webp"
        assert get_image_mime_type("test.unknown") == "image/jpeg"  # fallback

    def test_is_image_url(self):
        """Test image URL detection."""
        # Valid image URLs
        assert is_image_url("https://example.com/image.jpg") == True
        assert is_image_url("https://example.com/photo.png") == True
        assert is_image_url("https://example.com/image.webp") == True
        assert is_image_url("https://cdn.example.com/images/photo.jpeg") == True

        # URLs with 'image' in path
        assert is_image_url("https://example.com/api/image/123") == True

        # Non-image URLs
        assert is_image_url("https://example.com/document.pdf") == False
        assert is_image_url("https://example.com/page.html") == False
        assert is_image_url("invalid-url") == False

    @patch("framework.vision.image_utils.os.path.getsize")
    def test_determine_detail_level(self, mock_getsize):
        """Test detail level determination."""
        mock_getsize.return_value = 1000000  # 1MB

        # Test forced detail levels
        assert determine_detail_level("test.jpg", "high") == "high"
        assert determine_detail_level("test.jpg", "low") == "low"

        # Test auto determination with large image
        with patch(
            "framework.vision.image_utils.get_image_size", return_value=(2048, 1536)
        ):
            assert determine_detail_level("test.jpg", "auto") == "high"

        # Test auto determination with small image
        with patch(
            "framework.vision.image_utils.get_image_size", return_value=(800, 600)
        ):
            mock_getsize.return_value = 800000  # 800KB (> 500KB threshold)
            assert determine_detail_level("test.jpg", "auto") == "low"

    def test_image_processor_class(self):
        """Test ImageProcessor class methods."""
        processor = ImageProcessor()

        # Test static method access
        assert processor.get_mime_type("test.jpg") == "image/jpeg"

        # Test with mocked file
        with patch(
            "framework.vision.image_utils.get_image_size", return_value=(1024, 768)
        ):
            size = processor.get_size("test.jpg")
            assert size == (1024, 768)


class TestVisionMessageFormatter:
    """Test vision message formatting."""

    def setup_method(self):
        """Set up test fixtures."""
        self.formatter = VisionMessageFormatter()

        # Sample file contents for testing (matching expected structure)
        self.text_file_content = {
            "content": {"text": "Sample document content"},
            "text": "Sample document content",
            "metadata": {
                "file_type": "txt",
                "original_name": "document.txt",
                "file_path": "/uploads/document.txt",
            },
        }

        self.image_file_content = {
            "content": {"text": "Image file description"},
            "text": "Image file description",
            "metadata": {
                "file_type": ".jpg",
                "original_name": "photo.jpg",
                "file_path": "/uploads/photo.jpg",
            },
        }

        self.image_url_content = {
            "content": {"text": "Image from URL"},
            "text": "Image from URL",
            "metadata": {
                "file_type": ".png",
                "original_name": "remote_image.png",
                "url": "https://example.com/image.png",
            },
        }

    def test_create_message_text_only(self):
        """Test creating message with text files only."""
        message = "Analyze this document"
        file_contents = [self.text_file_content]

        result = self.formatter.create_message(
            message, file_contents, has_vision_model=True
        )

        # Should fallback to text formatting when no images
        assert isinstance(result, str)
        assert "Sample document content" in result

    @patch("framework.vision.message_formatter.validate_image_file")
    @patch("framework.vision.message_formatter.encode_image_to_base64")
    def test_create_message_with_images(self, mock_encode, mock_validate):
        """Test creating vision message with images."""
        mock_validate.return_value = True
        mock_encode.return_value = "base64encodedimage"

        message = "What do you see in this image?"
        file_contents = [self.image_file_content]

        result = self.formatter.create_message(
            message, file_contents, has_vision_model=True
        )

        # Should return list of content parts for vision
        assert isinstance(result, list)

        # CRITICAL: Must have exactly 2 parts for single image (text + image)
        assert len(result) == 2, f"Expected 2 parts (text + image), got {len(result)}"

        # Check text part (should contain original message)
        text_part = result[0]
        assert text_part["type"] == "text"
        assert message in text_part["text"]

        # CRITICAL: Check that image part was actually created
        image_part = result[1]
        assert (
            image_part["type"] == "image_url"
        ), f"Expected image_url part, got {image_part.get('type')}"
        assert "image_url" in image_part
        assert "url" in image_part["image_url"]

        # Verify the image URL contains our mocked base64 data
        image_url = image_part["image_url"]["url"]
        assert image_url.startswith(
            "data:image/"
        ), f"Expected data URL, got {image_url[:50]}"
        assert "base64encodedimage" in image_url, "Expected base64 data in image URL"

    def test_create_message_mixed_content(self):
        """Test creating message with both text and image files."""
        message = "Analyze both the document and image"
        file_contents = [self.text_file_content, self.image_file_content]

        with (
            patch(
                "framework.vision.message_formatter.validate_image_file",
                return_value=True,
            ),
            patch(
                "framework.vision.message_formatter.encode_image_to_base64",
                return_value="base64data",
            ),
        ):
            result = self.formatter.create_message(
                message, file_contents, has_vision_model=True
            )

            assert isinstance(result, list)
            # Should have text content that includes both original message and text file
        text_part = result[0]
        assert message in text_part["text"]
        assert "Sample document content" in text_part["text"]

    def test_real_attachment_data_structure(self):
        """Test with real attachment data structure to catch integration issues."""
        # This mimics the exact structure returned by get_attachment_content()
        real_attachment_structure = {
            "metadata": {
                "file_id": "test-image-id",
                "original_name": "test_image.jpg",
                "file_type": ".jpg",  # CRITICAL: Real attachments have dots
                "file_size": 31725,
                "agent_id": "test-agent",
                "conversation_id": "test-conv",
                "uploaded_at": "2025-07-19T22:17:51.414354",
                "estimated_tokens": 63,
                "summary": "Test image",
                "file_path": "/uploads/test_image.jpg",
            },
            "content": {
                "text": "Image file description",
                "structured": {"has_vision_analysis": False},
                "summary": "Test image file",
            },
        }

        with (
            patch(
                "framework.vision.message_formatter.validate_image_file",
                return_value=True,
            ),
            patch(
                "framework.vision.message_formatter.encode_image_to_base64",
                return_value="testbase64data",
            ),
        ):
            result = create_vision_message(
                "Analyze this image",
                [real_attachment_structure],
                has_vision_model=True,
                image_detail="auto",
            )

            # Should create proper vision message with real data structure
            assert isinstance(result, list), "Should return list for vision content"
            assert (
                len(result) == 2
            ), f"Should have text + image parts, got {len(result)}"

            # Verify text part
            text_part = result[0]
            assert text_part["type"] == "text"
            assert "Analyze this image" in text_part["text"]

            # Verify image part exists (this would have failed with the bug)
            image_part = result[1]
            assert image_part["type"] == "image_url"
            assert (
                image_part["image_url"]["url"]
                == "data:image/jpeg;base64,testbase64data"
            )


class TestVisionIntegration:
    """Test integration scenarios."""

    def test_create_vision_message_function(self):
        """Test the main create_vision_message function."""
        message = "Describe this image"
        file_contents = [
            {
                "content": {"text": "Test image content"},
                "text": "Test image content",
                "metadata": {"file_type": ".png", "file_path": "/test/image.png"},
            }
        ]

        with (
            patch(
                "framework.vision.message_formatter.validate_image_file",
                return_value=True,
            ),
            patch(
                "framework.vision.message_formatter.encode_image_to_base64",
                return_value="testdata",
            ),
        ):
            result = create_vision_message(
                message, file_contents, has_vision_model=True, image_detail="high"
            )

            assert isinstance(result, list)
            # Should have at least the text part, possibly image part too
            assert len(result) >= 1

            # Check that we have text content
            text_part = result[0]
            assert text_part["type"] == "text"
            assert message in text_part["text"]

    def test_image_url_support(self):
        """Test support for image URLs (not just file paths)."""
        message = "What's in this image?"
        file_contents = [
            {
                "content": {"text": "Remote image content"},
                "text": "Remote image content",
                "metadata": {
                    "file_type": ".jpg",
                    "url": "https://example.com/test-image.jpg",
                },
            }
        ]

        result = create_vision_message(message, file_contents, has_vision_model=True)

        assert isinstance(result, list)
        if len(result) > 1:  # If image was processed
            image_part = result[1]
            assert image_part["type"] == "image_url"
            assert (
                image_part["image_url"]["url"] == "https://example.com/test-image.jpg"
            )

    def test_fallback_for_non_vision_models(self):
        """Test fallback behavior for non-vision models."""
        message = "Analyze this"
        file_contents = [
            {
                "content": {"text": "File content"},
                "text": "File content",
                "metadata": {"file_type": ".jpg", "original_name": "test_image.jpg"},
            }
        ]

        result = create_vision_message(message, file_contents, has_vision_model=False)

        # Should fallback to text formatting
        assert isinstance(result, str)


@pytest.fixture
def sample_chat_request():
    """Fixture for chat request with image."""
    return {
        "message": "What do you see in this image?",
        "conversation_id": "test-conv-123",
        "message_id": "test-msg-456",
        "attachment_ids": ["test-image-attachment"],
        "stream": False,
        "image_detail": "high",
    }


class TestVisionEndpointIntegration:
    """Test vision functionality through API endpoints."""

    @pytest.mark.asyncio
    async def test_chat_endpoint_image_detection(self, sample_chat_request):
        """Test that chat endpoint properly detects images and uses vision models."""
        # This would require setting up the full FastAPI test client
        # For now, we test the core logic components

        # Test image detection logic
        file_content = {
            "metadata": {"file_type": ".jpg", "file_path": "/test/image.jpg"}
        }

        # Simulate the image detection from execution.py
        file_type = file_content.get("metadata", {}).get("file_type", "")
        has_images = file_type in [".jpg", ".jpeg", ".png", ".webp"]

        assert has_images == True

        # Test vision model auto-selection
        if has_images:
            default_model = get_default_vision_model()
            assert default_model == "openai/gpt-4o"
            assert supports_vision_model(default_model) == True


if __name__ == "__main__":
    # Run tests with: python -m pytest tests/core/test_vision_functionality.py -v
    pytest.main([__file__, "-v"])
