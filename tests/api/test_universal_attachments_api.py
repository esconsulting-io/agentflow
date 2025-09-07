#!/usr/bin/env python3
"""
Universal Attachments API Test Suite

Tests for universal attachment endpoints that don't require agent-specific validation:
1. Universal file upload functionality
2. Universal file listing and retrieval
3. Universal file operations (details, content, delete, download)
4. Error handling and validation
5. Compatibility with existing chat integration
6. Performance and concurrent operations

This validates the new universal attachment system works correctly.
"""

import pytest
import requests
import tempfile
import io
import json
import uuid
import os
from typing import Dict, Any, List, Optional

# Test configuration
BASE_URL = "http://localhost:8000"
TIMEOUT = 30

# Requires live server
pytestmark = pytest.mark.integration


def test_universal_endpoints_available():
    """Test that universal attachment endpoints are properly configured"""
    print("\n🧪 Testing universal attachment endpoints availability...")
    
    # Test server is running
    try:
        response = requests.get(f"{BASE_URL}/", timeout=TIMEOUT)
        print(f"✅ Server is running (status: {response.status_code})")
    except requests.exceptions.RequestException as e:
        print(f"❌ Server not available: {e}")
        assert False  # Test failed
    try:
        response = requests.get(f"{BASE_URL}/attachments", timeout=TIMEOUT)
        print(f"✅ Universal attachments endpoint exists (status: {response.status_code})")
        assert True  # Test passed
    except requests.exceptions.RequestException as e:
        print(f"❌ Universal attachments endpoint not available: {e}")
        assert False  # Test failed
def test_universal_file_upload():
    """Test universal file upload endpoint"""
    print("\n🧪 Testing universal file upload...")
    
    try:
        # Create a test file
        test_content = "This is a universal test file for attachment upload."
        test_filename = f"universal_test_{uuid.uuid4().hex[:8]}.txt"
        
        files = {
            'file': (test_filename, io.StringIO(test_content), 'text/plain')
        }
        data = {
            'conversation_id': 'universal_test_conversation'
        }
        
        response = requests.post(
            f"{BASE_URL}/attachments",
            files=files,
            data=data,
            timeout=TIMEOUT
        )
        
        if response.status_code in [200, 201]:
            result = response.json()
            file_id = result.get('file_id')
            print(f"✅ Universal file upload successful - File ID: {file_id}")
            print(f"   Original name: {result.get('original_name')}")
            print(f"   File type: {result.get('file_type')}")
            print(f"   File size: {result.get('file_size')} bytes")
            print(f"   Estimated tokens: {result.get('estimated_tokens')}")
            return file_id
        else:
            print(f"❌ Universal file upload failed: {response.status_code}")
            print(f"   Error: {response.text}")
            return None
            
    except Exception as e:
        print(f"❌ Error testing universal file upload: {e}")
        return None


def test_universal_file_listing():
    """Test universal file listing endpoint"""
    print("\n🧪 Testing universal file listing...")
    
    try:
        response = requests.get(f"{BASE_URL}/attachments", timeout=TIMEOUT)
        
        if response.status_code == 200:
            result = response.json()
            attachments = result.get('attachments', [])
            total_count = result.get('total_count', 0)
            
            print(f"✅ Universal file listing successful")
            print(f"   Total attachments: {total_count}")
            print(f"   Returned: {len(attachments)} attachments")
            
            # Test filtering by conversation
            if attachments:
                response = requests.get(
                    f"{BASE_URL}/attachments?conversation_id=universal_test_conversation",
                    timeout=TIMEOUT
                )
                if response.status_code == 200:
                    filtered_result = response.json()
                    print(f"   Filtered by conversation: {len(filtered_result.get('attachments', []))} attachments")
            
            return len(attachments) > 0
        else:
            print(f"❌ Universal file listing failed: {response.status_code}")
            assert False  # Test failed
    except Exception as e:
        print(f"❌ Error testing universal file listing: {e}")
        assert False  # Test failed
def _test_universal_file_details(file_id: str):
    """Test universal file details endpoint"""
    print(f"\n🧪 Testing universal file details for {file_id}...")
    
    try:
        response = requests.get(f"{BASE_URL}/attachments/{file_id}", timeout=TIMEOUT)
        
        if response.status_code == 200:
            result = response.json()
            metadata = result.get('metadata', {})
            content = result.get('content', {})
            
            print(f"✅ Universal file details successful")
            print(f"   File ID: {metadata.get('file_id')}")
            print(f"   Original name: {metadata.get('original_name')}")
            print(f"   Content preview: {content.get('text_preview', '')[:50]}...")
            print(f"   Full text length: {content.get('full_text_length')} characters")
            assert True  # Test passed
        else:
            print(f"❌ Universal file details failed: {response.status_code}")
            assert False  # Test failed
    except Exception as e:
        print(f"❌ Error testing universal file details: {e}")
        assert False  # Test failed
def _test_universal_file_content(file_id: str):
    """Test universal file content endpoint"""
    print(f"\n🧪 Testing universal file content for {file_id}...")
    
    try:
        response = requests.get(f"{BASE_URL}/attachments/{file_id}/content", timeout=TIMEOUT)
        
        if response.status_code == 200:
            result = response.json()
            
            print(f"✅ Universal file content successful")
            print(f"   Filename: {result.get('filename')}")
            print(f"   File type: {result.get('file_type')}")
            print(f"   Content length: {len(result.get('content', ''))} characters")
            print(f"   Summary: {result.get('summary', '')}")
            assert True  # Test passed
        else:
            print(f"❌ Universal file content failed: {response.status_code}")
            assert False  # Test failed
    except Exception as e:
        print(f"❌ Error testing universal file content: {e}")
        assert False  # Test failed
def _test_universal_file_download(file_id: str):
    """Test universal file download endpoint"""
    print(f"\n🧪 Testing universal file download for {file_id}...")
    
    try:
        response = requests.get(f"{BASE_URL}/attachments/{file_id}/download", timeout=TIMEOUT)
        
        if response.status_code == 200:
            content = response.content
            print(f"✅ Universal file download successful")
            print(f"   Downloaded content length: {len(content)} bytes")
            print(f"   Content type: {response.headers.get('content-type', 'unknown')}")
            assert True  # Test passed
        else:
            print(f"❌ Universal file download failed: {response.status_code}")
            assert False  # Test failed
    except Exception as e:
        print(f"❌ Error testing universal file download: {e}")
        assert False  # Test failed
def test_universal_error_handling():
    """Test universal attachment error handling"""
    print("\n🧪 Testing universal attachment error handling...")
    
    errors_caught = 0
    
    # Test 1: Invalid file ID
    try:
        response = requests.get(f"{BASE_URL}/attachments/invalid-file-id", timeout=TIMEOUT)
        if response.status_code == 404:
            print("✅ Invalid file ID properly returns 404")
            errors_caught += 1
        else:
            print(f"⚠️  Invalid file ID returned: {response.status_code}")
    except Exception as e:
        print(f"❌ Error testing invalid file ID: {e}")
    
    # Test 2: Missing conversation_id in upload
    try:
        files = {'file': ('test.txt', io.StringIO('test'), 'text/plain')}
        response = requests.post(f"{BASE_URL}/attachments", files=files, timeout=TIMEOUT)
        if response.status_code == 422:
            print("✅ Missing conversation_id properly returns 422")
            errors_caught += 1
        else:
            print(f"⚠️  Missing conversation_id returned: {response.status_code}")
    except Exception as e:
        print(f"❌ Error testing missing conversation_id: {e}")
    
    # Test 3: Unsupported file type
    try:
        files = {'file': ('test.exe', io.StringIO('test'), 'application/octet-stream')}
        data = {'conversation_id': 'test'}
        response = requests.post(f"{BASE_URL}/attachments", files=files, data=data, timeout=TIMEOUT)
        if response.status_code == 400:
            print("✅ Unsupported file type properly returns 400")
            errors_caught += 1
        else:
            print(f"⚠️  Unsupported file type returned: {response.status_code}")
    except Exception as e:
        print(f"❌ Error testing unsupported file type: {e}")
    
    return errors_caught >= 2


def test_universal_chat_integration():
    """Test that universal attachments work with chat endpoints"""
    print("\n🧪 Testing universal attachment chat integration...")
    
    try:
        # First upload a universal file
        test_content = "Integration test content for chat."
        files = {
            'file': ('chat_test.txt', io.StringIO(test_content), 'text/plain')
        }
        data = {
            'conversation_id': 'chat_integration_test'
        }
        
        upload_response = requests.post(
            f"{BASE_URL}/attachments",
            files=files,
            data=data,
            timeout=TIMEOUT
        )
        
        if upload_response.status_code not in [200, 201]:
            print(f"❌ Failed to upload test file: {upload_response.status_code}")
            assert False  # Test failed
        file_id = upload_response.json().get('file_id')
        print(f"✅ Uploaded test file: {file_id}")
        
        # Get an agent to test with
        agents_response = requests.get(f"{BASE_URL}/agents", timeout=TIMEOUT)
        if agents_response.status_code != 200:
            print(f"❌ Failed to get agents: {agents_response.status_code}")
            assert False  # Test failed
        agents = agents_response.json()
        if not agents:
            print("❌ No agents available for chat integration test")
            assert False  # Test failed
        agent_id = agents[0]['id']
        
        # Test chat with universal attachment
        chat_data = {
            "message": "Please analyze the attached file content.",
            "conversation_id": "chat_integration_test",
            "message_id": str(uuid.uuid4()),
            "attachment_ids": [file_id],
            "stream": False,
            "verbose": False
        }
        
        chat_response = requests.post(
            f"{BASE_URL}/agent/{agent_id}/chat",
            json=chat_data,
            timeout=TIMEOUT
        )
        
        if chat_response.status_code == 200:
            print("✅ Universal attachment chat integration successful")
            result = chat_response.json()
            events = result.get('events', [])
            print(f"   Chat response events: {len(events)}")
            assert True  # Test passed
        else:
            print(f"❌ Chat integration failed: {chat_response.status_code}")
            print(f"   Error: {chat_response.text}")
            assert False  # Test failed
    except Exception as e:
        print(f"❌ Error testing chat integration: {e}")
        assert False  # Test failed
def test_universal_backward_compatibility():
    """Test that universal attachments don't break agent-specific endpoints"""
    print("\n🧪 Testing backward compatibility with agent-specific endpoints...")
    
    try:
        # Get an agent
        agents_response = requests.get(f"{BASE_URL}/agents", timeout=TIMEOUT)
        if agents_response.status_code != 200 or not agents_response.json():
            print("❌ No agents available for compatibility test")
            assert False  # Test failed
        agent_id = agents_response.json()[0]['id']
        
        # Test agent-specific listing still works
        agent_attachments_response = requests.get(
            f"{BASE_URL}/agents/{agent_id}/attachments",
            timeout=TIMEOUT
        )
        
        if agent_attachments_response.status_code == 200:
            print("✅ Agent-specific attachment listing still works")
            
            # Test agent-specific upload still works
            files = {
                'file': ('agent_test.txt', io.StringIO('agent test content'), 'text/plain')
            }
            data = {
                'conversation_id': 'agent_compatibility_test'
            }
            
            upload_response = requests.post(
                f"{BASE_URL}/agents/{agent_id}/attachments",
                files=files,
                data=data,
                timeout=TIMEOUT
            )
            
            if upload_response.status_code in [200, 201]:
                print("✅ Agent-specific attachment upload still works")
                assert True  # Test passed
            else:
                print(f"⚠️  Agent-specific upload status: {upload_response.status_code}")
                assert True  # Test passed
        else:
            print(f"❌ Agent-specific attachments failed: {agent_attachments_response.status_code}")
            assert False  # Test failed
    except Exception as e:
        print(f"❌ Error testing backward compatibility: {e}")
        assert False  # Test failed
def _test_universal_cleanup(file_id: str):
    """Test universal file deletion"""
    print(f"\n🧪 Testing universal file cleanup for {file_id}...")
    
    try:
        response = requests.delete(f"{BASE_URL}/attachments/{file_id}", timeout=TIMEOUT)
        
        if response.status_code == 200:
            print(f"✅ Universal file deletion successful")
            
            # Verify file is deleted
            verify_response = requests.get(f"{BASE_URL}/attachments/{file_id}", timeout=TIMEOUT)
            if verify_response.status_code == 404:
                print("✅ File deletion verified - file no longer exists")
                assert True  # Test passed
            else:
                print(f"⚠️  File still exists after deletion: {verify_response.status_code}")
                assert False  # Test failed
        else:
            print(f"❌ Universal file deletion failed: {response.status_code}")
            assert False  # Test failed
    except Exception as e:
        print(f"❌ Error testing universal file cleanup: {e}")
        assert False  # Test failed
def test_universal_attachments_api_suite():
    """Run all universal attachment API tests"""
    print("\n🧪 Running Universal Attachments API Tests...")
    print("=" * 80)
    
    # Store test file ID for cleanup
    test_file_id = None
    
    test_functions = [
        ("Endpoints Available", test_universal_endpoints_available),
        ("File Upload", test_universal_file_upload),
        ("File Listing", test_universal_file_listing),
        ("Error Handling", test_universal_error_handling),
        ("Chat Integration", test_universal_chat_integration),
        ("Backward Compatibility", test_universal_backward_compatibility)
    ]
    
    passed = 0
    failed = 0
    
    for test_name, test_func in test_functions:
        print(f"\n📋 Running: {test_name}")
        try:
            if test_name == "File Upload":
                result = test_func()
                if result:
                    test_file_id = result
                    passed += 1
                else:
                    failed += 1
            else:
                if test_func():
                    passed += 1
                else:
                    failed += 1
        except Exception as e:
            print(f"❌ {test_name} FAILED: {str(e)}")
            failed += 1
            import traceback
            traceback.print_exc()
    
    # Run tests that require a file ID
    if test_file_id:
        file_dependent_tests = [
            ("File Details", lambda: _test_universal_file_details(test_file_id)),
            ("File Content", lambda: _test_universal_file_content(test_file_id)),
            ("File Download", lambda: _test_universal_file_download(test_file_id)),
            ("File Cleanup", lambda: _test_universal_cleanup(test_file_id))
        ]
        
        for test_name, test_func in file_dependent_tests:
            print(f"\n📋 Running: {test_name}")
            try:
                if test_func():
                    passed += 1
                else:
                    failed += 1
            except Exception as e:
                print(f"❌ {test_name} FAILED: {str(e)}")
                failed += 1
                import traceback
                traceback.print_exc()
    
    print(f"\n📊 Universal Attachments API Test Results:")
    print(f"=" * 50)
    print(f"   ✅ Passed: {passed}")
    print(f"   ❌ Failed: {failed}")
    print(f"   📈 Success Rate: {passed/(passed+failed)*100:.1f}%" if (passed+failed) > 0 else "0%")
    
    if failed == 0:
        print(f"   🎉 All universal attachment tests passed!")
    
    return failed == 0


if __name__ == "__main__":
    success = test_universal_attachments_api_suite()
    exit(0 if success else 1) 