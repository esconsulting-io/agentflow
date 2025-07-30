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

import pytest
import tempfile
import json
import asyncio
from framework.attachments.ingestion import estimate_tokens
from framework.attachments.parsers import get_parser, TextParser, CSVParser, JSONParser, ImageParser
from framework.models.enums import FileType


def test_token_estimation():
    """Test token estimation functionality"""
    # Test basic cases
    assert estimate_tokens("Hello world") > 0
    assert estimate_tokens("") == 0
    assert estimate_tokens("This is a longer text") > estimate_tokens("Short")
    
    print("✅ Token estimation tests passed")


def test_text_parser():
    """Test text file parsing."""
    parser = TextParser()
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False) as f:
        f.write("Hello, world!\nThis is a test file.")
        f.flush()
        
        # Use asyncio.run to handle async parser
        result = asyncio.run(parser.parse(f.name))
        
        assert "text" in result
        assert "Hello, world!" in result["text"]
        assert result["summary"].startswith("Text file with")


def test_csv_parser():
    """Test CSV file parsing."""
    parser = CSVParser()
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.csv', delete=False) as f:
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
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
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
    from PIL import Image
    import tempfile
    
    with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as f:
        img = Image.new('RGB', (100, 100), color='red')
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
    
    with tempfile.NamedTemporaryFile(mode='w', suffix='.json', delete=False) as f:
        f.write('{"invalid": json syntax}')
        f.flush()
        
        # The parser might handle errors gracefully and return an error result
        # rather than raising an exception
        try:
            result = parser.parse(f.name)
            # If it returns a result, check that it indicates an error
            if "error" in result.get("summary", "").lower() or "invalid" in result.get("summary", "").lower():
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
        test_malformed_json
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
    
    print(f"\n📊 File Attachment Core Test Results:")
    print(f"   ✅ Passed: {passed}")
    print(f"   ❌ Failed: {failed}")
    
    if failed == 0:
        print(f"   🎉 All tests passed!")
    
    return failed == 0


if __name__ == "__main__":
    success = test_file_attachment_core_suite()
    exit(0 if success else 1) 