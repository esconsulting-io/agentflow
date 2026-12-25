"""Exact parser and token-counting contracts for file attachments."""

import os
from pathlib import Path

from PIL import Image
import pytest

from agentflow_core.attachments.ingestion import count_attachment_tokens
from agentflow_core.attachments.parsers import CSVParser, ImageParser, JSONParser, TextParser, get_parser
from agentflow_core.image_formats import MAX_IMAGE_SIZE
from agentflow_core.vision.analyzer import VisionAnalysisError


async def test_token_counting_uses_the_model_tokenizer():
    counts = {
        text: await count_attachment_tokens(text) for text in ("", "Hello world", "Short", "This is a longer text")
    }

    assert counts == {
        "": 0,
        "Hello world": 2,
        "Short": 1,
        "This is a longer text": 5,
    }


async def test_text_parser_preserves_content_and_summary(tmp_path):
    original_content = "Hello, world!\nThis is a test file."
    file_path = tmp_path / "document.txt"
    file_path.write_text(original_content, encoding="utf-8")

    result = await TextParser().parse(str(file_path))

    assert result == {
        "text": original_content,
        "structured": None,
        "summary": "Text file with 7 words",
    }


async def test_csv_parser_preserves_schema_counts_and_preview_values(tmp_path):
    file_path = tmp_path / "people.csv"
    file_path.write_text("name,age,city\nJohn,25,NYC\nJane,30,SF", encoding="utf-8")

    result = await CSVParser().parse(str(file_path))

    assert result["structured"] == {
        "schema": {"name": "str", "age": "int64", "city": "str"},
        "row_count": 2,
        "column_count": 3,
    }
    assert result["summary"] == "CSV preview with up to 2 rows, 3 columns"
    assert all(value in result["text"] for value in ("John", "25", "NYC", "Jane", "30", "SF"))


async def test_json_parser_preserves_structured_content(tmp_path):
    file_path = tmp_path / "person.json"
    file_path.write_text('{"name": "John", "age": 25}', encoding="utf-8")

    result = await JSONParser().parse(str(file_path))

    assert result == {
        "text": 'JSON File: person.json\n\n{\n  "name": "John",\n  "age": 25\n}',
        "summary": "JSON file",
    }


async def test_image_parser_keeps_metadata_when_vision_analysis_fails(tmp_path, monkeypatch):
    file_path = tmp_path / "square.png"
    Image.new("RGB", (100, 100), color="red").save(file_path)
    parser = ImageParser()

    async def _no_analysis(_file_path, *, prompt):  # noqa: ARG001
        raise VisionAnalysisError("Vision response had no content")

    monkeypatch.setattr(parser.vision_analyzer, "analyze_image_from_path", _no_analysis)

    result = await parser.parse(str(file_path))

    summary = "Image: square.png (100x100, PNG)"
    assert result == {
        "text": summary,
        "structured": {"width": 100, "height": 100, "format": "PNG"},
        "summary": summary,
    }


async def test_image_parser_skips_vision_for_images_over_provider_limit(tmp_path, monkeypatch):
    file_path = tmp_path / "large.png"
    Image.new("RGB", (100, 100), color="red").save(file_path)
    parser = ImageParser()

    original_stat = Path.stat

    def oversized_stat(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        if path == file_path:
            fields = list(result)
            fields[6] = MAX_IMAGE_SIZE + 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", oversized_stat)

    async def _unexpected_analysis(_file_path, *, prompt):  # noqa: ARG001
        raise AssertionError("oversized images must not be sent to vision")

    monkeypatch.setattr(parser.vision_analyzer, "analyze_image_from_path", _unexpected_analysis)

    result = await parser.parse(str(file_path))

    assert result["summary"] == "Image: large.png (100x100, PNG)"
    assert result["structured"] == {"width": 100, "height": 100, "format": "PNG"}


def test_get_parser_rejects_unsupported_file_type():
    with pytest.raises(ValueError, match=r"^Unsupported file type: \.exe$"):
        get_parser("report.exe")
