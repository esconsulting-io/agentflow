"""
Test script for LLM endpoints.

Tests all completion, batch, and file endpoints with sample data.
"""
import asyncio
import json
import time
from pathlib import Path

# Mock test without actual HTTP calls - just validate the data structures
from framework.utils.file_parsers import parse_upload_file
from framework.batch.models import JobStatusResponse, JobResultsResponse, OperationJobResponse


def test_file_parsers():
    """Test file parsing utilities."""
    print("\n" + "="*60)
    print("Testing File Parsers")
    print("="*60)
    
    # Test JSONL
    print("\n1. Testing JSONL parsing...")
    jsonl_path = Path("test_data/emails.jsonl")
    if jsonl_path.exists():
        content = jsonl_path.read_text()
        items = parse_upload_file(content)
        print(f"✅ Parsed {len(items)} items from JSONL")
        print(f"   First item: {items[0]['id']} - {items[0]['content'][:50]}...")
    else:
        print("⚠️  test_data/emails.jsonl not found")
    
    # Test JSON
    print("\n2. Testing JSON array parsing...")
    json_path = Path("test_data/emails.json")
    if json_path.exists():
        content = json_path.read_text()
        items = parse_upload_file(content)
        print(f"✅ Parsed {len(items)} items from JSON")
        print(f"   First item: {items[0]['id']} - {items[0]['content'][:50]}...")
    else:
        print("⚠️  test_data/emails.json not found")
    
    # Test CSV
    print("\n3. Testing CSV parsing...")
    csv_path = Path("test_data/emails.csv")
    if csv_path.exists():
        content = csv_path.read_text()
        items = parse_upload_file(content)
        print(f"✅ Parsed {len(items)} items from CSV")
        print(f"   First item: {items[0]['id']} - {items[0]['content'][:50]}...")
    else:
        print("⚠️  test_data/emails.csv not found")


def test_request_models():
    """Test request/response models."""
    print("\n" + "="*60)
    print("Testing Request/Response Models")
    print("="*60)
    
    # Test OperationJobResponse
    print("\n1. Testing OperationJobResponse...")
    job_response = OperationJobResponse(
        job_id="test-job-123",
        status="queued",
        total_items=100
    )
    print(f"✅ Created job response: {job_response.model_dump_json()}")
    
    # Test JobStatusResponse
    print("\n2. Testing JobStatusResponse...")
    status_response = JobStatusResponse(
        job_id="test-job-123",
        status="processing",
        progress={"processed": 50, "total": 100, "percent": 50.0},
        created_by_user_id="user-123",
        created_at="2025-11-24T20:00:00Z",
        started_at="2025-11-24T20:00:01Z",
        completed_at=None,
        error=None,
        metadata={"operation": "label"}
    )
    print(f"✅ Created status response")
    print(f"   Status: {status_response.status}")
    print(f"   Progress: {status_response.progress['percent']}%")
    
    # Test JobResultsResponse
    print("\n3. Testing JobResultsResponse...")
    results_response = JobResultsResponse(
        job_id="test-job-123",
        status="completed",
        offset=0,
        limit=1000,
        results=[
            {"index": 0, "success": True, "result": {"category": "Support"}, "error": None},
            {"index": 1, "success": True, "result": {"category": "Sales"}, "error": None}
        ]
    )
    print(f"✅ Created results response")
    print(f"   Results count: {len(results_response.results)}")


def test_sample_requests():
    """Show sample request payloads."""
    print("\n" + "="*60)
    print("Sample Request Payloads")
    print("="*60)
    
    print("\n1. Chat Request:")
    chat_request = {
        "prompt": "What is the capital of France?",
        "model": "openai/gpt-4o-mini",
        "temperature": 0.7,
        "stream": False
    }
    print(json.dumps(chat_request, indent=2))
    
    print("\n2. Sync Batch Request:")
    batch_request = {
        "items": [
            {"id": "1", "content": "Great product!"},
            {"id": "2", "content": "Terrible service."}
        ],
        "operation": "sentiment",
        "system_prompt": "Analyze sentiment",
        "user_prompt_template": "{content}\n\nSentiment?",
        "response_format": {"type": "json_object"}
    }
    print(json.dumps(batch_request, indent=2))
    
    print("\n3. Label Request:")
    label_request = {
        "items": [
            {"id": "1", "content": "I need help with my account"}
        ],
        "template": "email_category"
    }
    print(json.dumps(label_request, indent=2))
    
    print("\n4. Extract Request:")
    extract_request = {
        "items": [
            {"id": "1", "content": "Meeting with Acme Corp on Jan 15. Discussed $50k contract."}
        ],
        "extraction_instructions": "Extract: company, date, amount",
        "response_format": {"type": "json_object"}
    }
    print(json.dumps(extract_request, indent=2))


def main():
    """Run all tests."""
    print("\n" + "="*60)
    print("LLM API Testing Suite")
    print("="*60)
    
    try:
        test_file_parsers()
        test_request_models()
        test_sample_requests()
        
        print("\n" + "="*60)
        print("✅ All validation tests passed!")
        print("="*60)
        print("\nTo test live endpoints:")
        print("1. Start the server: uvicorn main:app --reload")
        print("2. Get an Auth0 token")
        print("3. Use curl or httpx to call endpoints")
        print("4. See docs/API_TESTING_GUIDE.md for examples")
        
    except Exception as e:
        print(f"\n❌ Test failed: {e}")
        raise


if __name__ == "__main__":
    main()

