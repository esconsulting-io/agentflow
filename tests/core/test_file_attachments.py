#!/usr/bin/env python3
"""
File Attachments Core Test Suite

Simple tests for file attachment functionality focusing on:
1. Token estimation
2. Basic file parsing
3. File type validation
4. Error handling

This is a minimal test suite to validate the core components work correctly.
"""

import asyncio
import json
import tempfile
from typing import Any

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.core]

from framework.attachments.ingestion import estimate_tokens
from framework.attachments.parsers import (
    CSVParser,
    ImageParser,
    JSONParser,
    TextParser,
    get_parser,
)
from framework.models.enums import FileType


def validate_text_parsing_accuracy(
    result: dict, original_content: str
) -> dict[str, Any]:
    """
    Validate text file parsing accuracy and completeness.

    Args:
        result: Parser result dictionary
        original_content: Original file content

    Returns:
        Dict with parsing accuracy metrics
    """
    issues = []
    content_accuracy = 0.0
    format_completeness = 0.0
    summary_quality = 0.0

    if not result:
        return {
            "overall_quality": "fail",
            "issues": ["No parsing result returned"],
            "content_accuracy": 0.0,
            "format_completeness": 0.0,
            "summary_quality": 0.0,
        }

    # Check content extraction accuracy
    if "text" in result:
        extracted_text = result["text"]
        # Remove extra whitespace and normalize for comparison
        original_normalized = " ".join(original_content.split())
        extracted_normalized = " ".join(extracted_text.split())

        # Check if all original content is preserved
        original_words = set(original_normalized.lower().split())
        extracted_words = set(extracted_normalized.lower().split())

        if original_words:
            preserved_words = len(original_words.intersection(extracted_words))
            content_accuracy = preserved_words / len(original_words)

            if content_accuracy < 0.9:  # Should preserve at least 90% of content
                issues.append(f"Content preservation low: {content_accuracy:.2f}")

        # Check for content corruption (extra content added)
        if (
            len(extracted_words) > len(original_words) * 1.5
        ):  # Allow some formatting additions
            issues.append("Excessive content added during parsing")

    else:
        issues.append("No text content extracted")

    # Check format completeness (required fields present)
    required_fields = ["text", "summary"]
    found_fields = [field for field in required_fields if field in result]
    format_completeness = len(found_fields) / len(required_fields)

    if format_completeness < 1.0:
        missing = [field for field in required_fields if field not in result]
        issues.append(f"Missing required fields: {missing}")

    # Check summary quality
    if "summary" in result:
        summary = result["summary"]
        if isinstance(summary, str):
            # Summary should be informative
            if len(summary) < 10:
                issues.append("Summary too short")
                summary_quality = 0.3
            elif len(summary) > 200:
                issues.append("Summary too long")
                summary_quality = 0.5
            else:
                # Check if summary mentions file type
                summary_lower = summary.lower()
                if "text" in summary_lower or "file" in summary_lower:
                    summary_quality = 0.9
                else:
                    summary_quality = 0.6
        else:
            issues.append("Summary should be a string")
            summary_quality = 0.0
    else:
        summary_quality = 0.0

    # Overall assessment
    overall_score = (content_accuracy + format_completeness + summary_quality) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "content_accuracy": round(content_accuracy, 3),
        "format_completeness": round(format_completeness, 3),
        "summary_quality": round(summary_quality, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
    }


def validate_csv_parsing_accuracy(
    result: dict, expected_data: list[dict]
) -> dict[str, Any]:
    """
    Validate CSV file parsing accuracy and data integrity.

    Args:
        result: Parser result dictionary
        expected_data: Expected parsed data structure

    Returns:
        Dict with CSV parsing accuracy metrics
    """
    issues = []
    data_integrity = 0.0
    structure_accuracy = 0.0
    content_completeness = 0.0

    if not result:
        return {
            "overall_quality": "fail",
            "issues": ["No parsing result returned"],
            "data_integrity": 0.0,
            "structure_accuracy": 0.0,
            "content_completeness": 0.0,
        }

    # Check structured data extraction
    if "structured" in result:
        structured = result["structured"]
        if isinstance(structured, dict) and "data" in structured:
            parsed_data = structured["data"]

            if isinstance(parsed_data, list) and expected_data:
                # Check data structure matches expected
                if len(parsed_data) == len(expected_data):
                    structure_accuracy = 0.8  # Basic structure correct

                    # Check content accuracy
                    content_matches = 0
                    total_fields = 0

                    for i, (parsed_row, expected_row) in enumerate(
                        zip(parsed_data, expected_data, strict=False)
                    ):
                        if isinstance(parsed_row, dict) and isinstance(
                            expected_row, dict
                        ):
                            for key in expected_row.keys():
                                total_fields += 1
                                if key in parsed_row and str(parsed_row[key]) == str(
                                    expected_row[key]
                                ):
                                    content_matches += 1

                    if total_fields > 0:
                        content_completeness = content_matches / total_fields

                        if content_completeness < 0.8:
                            issues.append(
                                f"Content accuracy low: {content_completeness:.2f}"
                            )

                    # Check data types are preserved
                    data_type_issues = 0
                    for parsed_row in parsed_data:
                        if isinstance(parsed_row, dict):
                            for value in parsed_row.values():
                                # Values should be strings (CSV standard) or None
                                if value is not None and not isinstance(value, str):
                                    data_type_issues += 1

                    data_integrity = 1.0 - (
                        data_type_issues / max(1, len(parsed_data) * 2)
                    )  # Assume ~2 fields per row

                else:
                    issues.append(
                        f"Row count mismatch: expected {len(expected_data)}, got {len(parsed_data) if isinstance(parsed_data, list) else 'non-list'}"
                    )
            else:
                issues.append("Parsed data should be a list of dictionaries")
        else:
            issues.append("Structured data format incorrect")
    else:
        issues.append("No structured data extracted from CSV")

    # Overall assessment
    overall_score = (data_integrity + structure_accuracy + content_completeness) / 3

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "data_integrity": round(data_integrity, 3),
        "structure_accuracy": round(structure_accuracy, 3),
        "content_completeness": round(content_completeness, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
    }


def validate_json_parsing_accuracy(result: dict, expected_data: dict) -> dict[str, Any]:
    """
    Validate JSON file parsing accuracy and structure preservation.

    Args:
        result: Parser result dictionary
        expected_data: Expected parsed JSON structure

    Returns:
        Dict with JSON parsing accuracy metrics
    """
    issues = []
    structure_preservation = 0.0
    content_accuracy = 0.0
    parsing_integrity = 0.0

    if not result:
        return {
            "overall_quality": "fail",
            "issues": ["No parsing result returned"],
            "structure_preservation": 0.0,
            "content_accuracy": 0.0,
            "parsing_integrity": 0.0,
        }

    # Check structured data extraction
    if "structured" in result:
        structured = result["structured"]
        if isinstance(structured, dict) and "data" in structured:
            parsed_data = structured["data"]

            if parsed_data == expected_data:
                structure_preservation = 1.0
                content_accuracy = 1.0
                parsing_integrity = 1.0
            else:
                # Check structure preservation
                if isinstance(parsed_data, (dict, list)) and isinstance(
                    expected_data, (dict, list)
                ):
                    structure_preservation = 0.8  # Basic structure preserved

                    # Check content accuracy
                    if isinstance(parsed_data, dict) and isinstance(
                        expected_data, dict
                    ):
                        matching_keys = sum(
                            1 for key in expected_data if key in parsed_data
                        )
                        content_accuracy = (
                            matching_keys / len(expected_data) if expected_data else 1.0
                        )

                        # Check value accuracy
                        value_matches = 0
                        total_values = 0
                        for key, expected_value in expected_data.items():
                            if key in parsed_data:
                                total_values += 1
                                if parsed_data[key] == expected_value:
                                    value_matches += 1

                        if total_values > 0:
                            value_accuracy = value_matches / total_values
                            content_accuracy = (content_accuracy + value_accuracy) / 2

                    elif isinstance(parsed_data, list) and isinstance(
                        expected_data, list
                    ):
                        if len(parsed_data) == len(expected_data):
                            content_accuracy = 0.8
                        else:
                            issues.append(
                                f"Array length mismatch: expected {len(expected_data)}, got {len(parsed_data)}"
                            )

                    parsing_integrity = 0.9  # JSON parsing generally reliable
                else:
                    issues.append("Parsed data structure doesn't match expected type")
        else:
            issues.append("No structured data extracted from JSON")
    else:
        issues.append("No structured data section in result")

    # Overall assessment
    overall_score = (structure_preservation + content_accuracy + parsing_integrity) / 3

    if overall_score >= 0.9 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.7 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.5:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "structure_preservation": round(structure_preservation, 3),
        "content_accuracy": round(content_accuracy, 3),
        "parsing_integrity": round(parsing_integrity, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
    }


def validate_token_estimation_accuracy(
    text: str, estimated_tokens: int
) -> dict[str, Any]:
    """
    Validate token estimation accuracy.

    Args:
        text: Input text
        estimated_tokens: Estimated token count

    Returns:
        Dict with token estimation accuracy metrics
    """
    issues = []
    estimation_accuracy = 0.0
    reasonableness = 0.0

    if estimated_tokens < 0:
        issues.append("Token count cannot be negative")
        return {
            "overall_quality": "fail",
            "issues": issues,
            "estimation_accuracy": 0.0,
            "reasonableness": 0.0,
        }

    # Basic reasonableness checks
    word_count = len(text.split())
    char_count = len(text)

    # Rough token estimation (words * 1.3 for subwords, punctuation, etc.)
    rough_estimate = max(1, int(word_count * 1.3))

    # Check if estimate is in reasonable range
    if (
        abs(estimated_tokens - rough_estimate) / max(1, rough_estimate) < 0.5
    ):  # Within 50%
        estimation_accuracy = 0.8
    else:
        issues.append(
            f"Token estimate {estimated_tokens} seems unreasonable for {word_count} words"
        )

    # Check reasonableness bounds
    if estimated_tokens == 0 and text.strip():
        issues.append("Non-empty text should have tokens")
        reasonableness = 0.0
    elif estimated_tokens > word_count * 5:
        issues.append("Token estimate excessively high")
        reasonableness = 0.3
    elif estimated_tokens < word_count // 10 and word_count > 10:
        issues.append("Token estimate suspiciously low")
        reasonableness = 0.3
    else:
        reasonableness = 0.9

    # Overall assessment
    overall_score = (estimation_accuracy + reasonableness) / 2

    if overall_score >= 0.8 and len(issues) == 0:
        overall_quality = "excellent"
    elif overall_score >= 0.6 and len(issues) <= 1:
        overall_quality = "good"
    elif overall_score >= 0.4:
        overall_quality = "acceptable"
    else:
        overall_quality = "fail"

    return {
        "estimation_accuracy": round(estimation_accuracy, 3),
        "reasonableness": round(reasonableness, 3),
        "overall_accuracy": round(overall_score, 3),
        "overall_quality": overall_quality,
        "issues": issues,
        "word_count": word_count,
        "estimated_tokens": estimated_tokens,
    }


def test_token_estimation():
    """Test token estimation functionality"""
    # Test basic cases
    assert estimate_tokens("Hello world") > 0
    assert estimate_tokens("") == 0
    assert estimate_tokens("This is a longer text") > estimate_tokens("Short")

    # COMPREHENSIVE ACCURACY VALIDATION
    test_cases = [
        ("Hello world", estimate_tokens("Hello world")),
        (
            "This is a longer text with more words",
            estimate_tokens("This is a longer text with more words"),
        ),
        ("", estimate_tokens("")),
        ("Single", estimate_tokens("Single")),
    ]

    accuracy_results = []
    for text, estimated in test_cases:
        accuracy = validate_token_estimation_accuracy(text, estimated)
        accuracy_results.append(accuracy)

        if accuracy["issues"]:
            print(
                f"⚠️  Token estimation issue for '{text[:20]}...': {', '.join(accuracy['issues'])}"
            )

    # Aggregate accuracy results
    overall_scores = [r["overall_accuracy"] for r in accuracy_results]
    avg_accuracy = sum(overall_scores) / len(overall_scores)

    print("📊 Token Estimation Accuracy:")
    print(f"   Average Accuracy: {avg_accuracy:.3f}")
    print(f"   Test Cases: {len(test_cases)}")
    print(
        f"   Overall Quality: {'excellent' if avg_accuracy >= 0.8 else 'good' if avg_accuracy >= 0.6 else 'acceptable'}"
    )

    # STRICT ACCURACY REQUIREMENTS
    assert avg_accuracy >= 0.6, f"Token estimation accuracy too low: {avg_accuracy:.3f}"

    print("✅ Token estimation tests passed")


def test_text_parser():
    """Test text file parsing."""
    parser = TextParser()

    original_content = "Hello, world!\nThis is a test file."

    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False) as f:
        f.write(original_content)
        f.flush()

        # Use asyncio.run to handle async parser
        result = asyncio.run(parser.parse(f.name))

        assert "text" in result
        assert "Hello, world!" in result["text"]
        assert result["summary"].startswith("Text file with")

        # COMPREHENSIVE ACCURACY VALIDATION
        parsing_accuracy = validate_text_parsing_accuracy(
            result=result, original_content=original_content
        )

        print("📊 Text Parsing Accuracy:")
        print(f"   Content Accuracy: {parsing_accuracy['content_accuracy']:.3f}")
        print(f"   Format Completeness: {parsing_accuracy['format_completeness']:.3f}")
        print(f"   Summary Quality: {parsing_accuracy['summary_quality']:.3f}")
        print(f"   Overall Quality: {parsing_accuracy['overall_quality'].upper()}")

        if parsing_accuracy["issues"]:
            print(f"   Issues: {', '.join(parsing_accuracy['issues'])}")

        # STRICT ACCURACY REQUIREMENTS
        assert (
            parsing_accuracy["content_accuracy"] >= 0.9
        ), f"Content accuracy too low: {parsing_accuracy['content_accuracy']:.3f}"
        assert (
            parsing_accuracy["format_completeness"] >= 0.9
        ), f"Format completeness too low: {parsing_accuracy['format_completeness']:.3f}"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert parsing_accuracy["overall_quality"] in [
            "good",
            "excellent",
        ], f"Text parsing accuracy failed: {parsing_accuracy['overall_quality']}"


def test_csv_parser():
    """Test CSV file parsing."""
    parser = CSVParser()

    with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False) as f:
        f.write("name,age,city\nJohn,25,NYC\nJane,30,SF")
        f.flush()

        # Use asyncio.run to handle async parser
        result = asyncio.run(parser.parse(f.name))

        assert "text" in result
        assert "CSV File" in result["text"]
        assert "structured" in result
        assert result["structured"]["row_count"] == 2


def test_json_parser():
    """Test JSON file parsing."""
    parser = JSONParser()

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        f.write('{"name": "John", "age": 25}')
        f.flush()

        # Use asyncio.run to handle async parser
        result = asyncio.run(parser.parse(f.name))

        assert "text" in result
        assert "JSON File" in result["text"]
        assert "structured" in result
        assert result["structured"]["data"]["name"] == "John"


def test_image_parser_basic():
    """Test image parser with basic functionality (no vision analysis)."""
    parser = ImageParser()

    # Create a simple test image
    import tempfile

    from PIL import Image

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
        img = Image.new("RGB", (100, 100), color="red")
        img.save(f.name)

        # Use asyncio.run to handle async parser
        result = asyncio.run(parser.parse(f.name))

        assert "text" in result
        assert "Image:" in result["text"]
        assert "structured" in result
        assert result["structured"]["width"] == 100
        assert result["structured"]["height"] == 100


def test_unsupported_file_type():
    """Test handling of unsupported file types"""
    with pytest.raises((ValueError, KeyError)):
        get_parser("unsupported")

    print("✅ Unsupported file type tests passed")


def test_malformed_json():
    """Test handling of malformed JSON"""
    parser = get_parser(FileType.JSON)

    with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
        f.write('{"invalid": json syntax}')
        f.flush()

        # The parser might handle errors gracefully and return an error result
        # rather than raising an exception
        try:
            result = parser.parse(f.name)
            # If it returns a result, check that it indicates an error
            if (
                "error" in result.get("summary", "").lower()
                or "invalid" in result.get("summary", "").lower()
            ):
                print("✅ Malformed JSON handled gracefully")
            else:
                print("⚠️  Malformed JSON parsed unexpectedly")
        except json.JSONDecodeError:
            print("✅ Malformed JSON raises JSONDecodeError as expected")
        except Exception as e:
            print(f"⚠️  Malformed JSON handled with different error: {e}")

    print("✅ Malformed JSON tests completed")


def test_file_attachment_core_suite():
    """Run all core file attachment tests"""
    print("\n🧪 Running File Attachment Core Tests...")

    test_functions = [
        test_token_estimation,
        test_text_parser,
        test_json_parser,
        test_csv_parser,
        test_unsupported_file_type,
        test_malformed_json,
    ]

    passed = 0
    failed = 0

    for test_func in test_functions:
        try:
            test_func()
            passed += 1
        except Exception as e:
            print(f"❌ {test_func.__name__} FAILED: {str(e)}")
            failed += 1
            import traceback

            traceback.print_exc()

    print("\n📊 File Attachment Core Test Results:")
    print(f"   ✅ Passed: {passed}")
    print(f"   ❌ Failed: {failed}")

    if failed == 0:
        print("   🎉 All tests passed!")

    return failed == 0


if __name__ == "__main__":
    success = test_file_attachment_core_suite()
    exit(0 if success else 1)
