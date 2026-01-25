"""
File parsing utilities.

Supports parsing of JSONL, JSON, and CSV file formats for batch processing.
"""
import csv
import io
import json
from typing import Any


def parse_upload_file(content: str) -> list[dict[str, Any]]:
    """
    Parse uploaded file content, attempting multiple formats.
    
    Tries formats in order:
    1. JSONL (newline-delimited JSON)
    2. JSON array
    3. CSV with headers
    
    Args:
        content: File content as string
        
    Returns:
        List of dictionaries representing items
        
    Raises:
        ValueError: If content cannot be parsed in any supported format
    """
    text = content.strip()
    
    if not text:
        return []
    
    items: list[dict[str, Any]] = []

    # Try JSONL (newline-delimited JSON)
    lines = text.splitlines()
    if len(lines) > 1:
        try:
            for line in lines:
                line = line.strip()
                if line:
                    parsed = json.loads(line)
                    # JSONL should have objects on each line, not arrays
                    if isinstance(parsed, dict):
                        items.append(parsed)
                    else:
                        # Not valid JSONL, try other formats
                        items.clear()
                        break
            if items:
                return items
        except json.JSONDecodeError:
            items.clear()

    # Try JSON array
    try:
        data = json.loads(text)
        if isinstance(data, list):
            # Ensure all items are dicts
            if all(isinstance(item, dict) for item in data):
                return data
        # Single object - wrap in list
        if isinstance(data, dict):
            return [data]
    except json.JSONDecodeError:
        pass

    # Fallback to CSV
    try:
        reader = csv.DictReader(io.StringIO(text))
        items = list(reader)
        # Ensure we actually got valid CSV data
        if items and all(isinstance(item, dict) for item in items):
            return items
    except (csv.Error, Exception):
        pass
    
    # If we get here, parsing failed
    raise ValueError(
        "Could not parse file. Supported formats: JSONL, JSON array, or CSV with headers."
    )


def parse_items_from_payload(raw_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Validate and normalize items from parsed file.
    
    Args:
        raw_items: List of raw item dictionaries
        
    Returns:
        List of validated item dictionaries
        
    Note:
        This is a pass-through for now, but can add validation logic here.
    """
    return raw_items


__all__ = ["parse_upload_file", "parse_items_from_payload"]

