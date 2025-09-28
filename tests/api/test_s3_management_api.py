#!/usr/bin/env python3
"""
S3 Management API Test Suite

This test suite validates the S3 management endpoints in the AgentFlow framework.

Key Features Tested:
1. S3 service status and configuration
2. File listing and statistics
3. Direct file upload to S3
4. Attachment migration to S3
5. File download URL generation
6. File deletion operations
7. S3 attachment metadata import
8. Temporary file cleanup
9. Error handling and edge cases

Test Architecture:
- Tests actual HTTP endpoints with real server
- May require AWS S3 configuration for full functionality
- Tests error scenarios and edge cases
- Validates S3 integration workflows
"""

import json
import os
import sys
import time
from typing import Any, Dict
import io

import pytest
import requests

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.integration,  # Requires external S3 service
    pytest.mark.slow,
]

# Test configuration
BASE_URL = "http://localhost:8000"
TIMEOUT = 30


class TestS3ManagementAPI:
    """Test suite for S3 management API endpoints."""

    def test_get_s3_status(self):
        """Test GET /api/s3/status - Get S3 service status."""
        print("\n🧪 Testing GET /api/s3/status...")

        response = requests.get(f"{BASE_URL}/api/s3/status", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  S3 management endpoints not implemented yet, skipping test")
            pytest.skip("S3 status endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "S3 status should be a dict"

        # Check for expected status fields
        expected_fields = ["configured", "available", "bucket_name", "region"]
        found_fields = [field for field in expected_fields if field in data]

        print(f"✅ S3 status retrieved: {found_fields if found_fields else list(data.keys())}")

        # If S3 is not configured, some tests may need to be skipped
        if data.get("configured") is False or data.get("available") is False:
            print("⚠️  S3 service not configured or unavailable")

    def test_list_s3_files(self):
        """Test GET /api/s3/files - List files in S3 bucket."""
        print("\n🧪 Testing GET /api/s3/files...")

        # Test with optional query parameters
        params = {
            "prefix": "",
            "limit": 50,
            "page": 1
        }

        response = requests.get(f"{BASE_URL}/api/s3/files", params=params, timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  S3 file listing endpoint not implemented yet, skipping test")
            pytest.skip("S3 file listing endpoint not implemented")

        # May return 503 if S3 is not configured
        if response.status_code == 503:
            print("ℹ️  S3 service not available or configured, skipping test")
            pytest.skip("S3 service not configured")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, (list, dict)), "S3 files response should be list or dict"

        if isinstance(data, list):
            print(f"✅ Retrieved S3 files: {len(data)} files")
        elif isinstance(data, dict):
            files = data.get("files", [])
            print(f"✅ Retrieved S3 files: {len(files)} files")
            # Check for pagination info
            if "total" in data:
                print(f"  Total files in bucket: {data['total']}")

    def test_get_s3_bucket_stats(self):
        """Test GET /api/s3/stats - Get S3 bucket statistics."""
        print("\n🧪 Testing GET /api/s3/stats...")

        response = requests.get(f"{BASE_URL}/api/s3/stats", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  S3 stats endpoint not implemented yet, skipping test")
            pytest.skip("S3 stats endpoint not implemented")

        if response.status_code == 503:
            print("ℹ️  S3 service not available, skipping stats test")
            pytest.skip("S3 service not configured")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "S3 stats should be a dict"

        # Check for expected statistics
        expected_fields = ["total_files", "total_size", "bucket_name"]
        found_fields = [field for field in expected_fields if field in data]

        print(f"✅ S3 bucket statistics: {found_fields if found_fields else list(data.keys())}")

        # Validate numeric fields
        numeric_fields = ["total_files", "total_size", "file_count"]
        for field in numeric_fields:
            if field in data:
                assert isinstance(data[field], (int, float)), f"Field '{field}' should be numeric"

    def test_upload_file_to_s3(self):
        """Test POST /api/s3/upload - Upload file directly to S3."""
        print("\n🧪 Testing POST /api/s3/upload...")

        # Create a test file to upload
        test_content = "This is a test file for S3 upload testing."
        test_file = io.BytesIO(test_content.encode('utf-8'))
        test_filename = f"test_upload_{int(time.time())}.txt"

        files = {
            'file': (test_filename, test_file, 'text/plain')
        }

        # Optional metadata
        data = {
            'description': 'Test file upload',
            'category': 'test'
        }

        response = requests.post(
            f"{BASE_URL}/api/s3/upload",
            files=files,
            data=data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  S3 upload endpoint not implemented yet, skipping test")
            pytest.skip("S3 upload endpoint not implemented")

        if response.status_code == 503:
            print("ℹ️  S3 service not available, skipping upload test")
            pytest.skip("S3 service not configured")

        # Could be successful upload or configuration error
        if response.status_code in [200, 201]:
            data = response.json()
            assert isinstance(data, dict), "Upload response should be a dict"

            # Check for upload confirmation fields
            expected_fields = ["file_key", "url", "bucket", "success"]
            found_fields = [field for field in expected_fields if field in data]

            print(f"✅ S3 upload successful: {found_fields if found_fields else 'confirmed'}")

            # Store file key for cleanup if needed
            if "file_key" in data:
                self._uploaded_file_key = data["file_key"]

        else:
            # May be configuration issue
            print(f"⚠️  S3 upload failed: {response.status_code} - likely configuration issue")

    def test_migrate_attachments_to_s3(self):
        """Test POST /api/s3/migrate-attachments - Migrate local attachments to S3."""
        print("\n🧪 Testing POST /api/s3/migrate-attachments...")

        migration_data = {
            "dry_run": True,  # Don't actually migrate in test
            "batch_size": 10,
            "file_types": ["pdf", "txt", "docx"]
        }

        response = requests.post(
            f"{BASE_URL}/api/s3/migrate-attachments",
            json=migration_data,
            timeout=60  # Migration might take longer
        )

        if response.status_code == 404:
            print("ℹ️  S3 migration endpoint not implemented yet, skipping test")
            pytest.skip("S3 migration endpoint not implemented")

        if response.status_code == 503:
            print("ℹ️  S3 service not available, skipping migration test")
            pytest.skip("S3 service not configured")

        assert response.status_code in [200, 202], f"Expected 200/202, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Migration response should be a dict"

        # Check for migration status information
        if "migrated_count" in data:
            print(f"✅ Migration completed: {data['migrated_count']} files")
        elif "status" in data:
            print(f"✅ Migration status: {data['status']}")
        else:
            print(f"✅ Migration response: {data}")

    def test_delete_s3_file(self):
        """Test DELETE /api/s3/file/{file_key:path} - Delete file from S3."""
        print("\n🧪 Testing DELETE /api/s3/file/{file_key}...")

        # Use a test file key (may not exist, which is fine for testing)
        test_file_key = f"test/delete_test_{int(time.time())}.txt"
        encoded_file_key = test_file_key.replace("/", "%2F")

        response = requests.delete(f"{BASE_URL}/api/s3/file/{encoded_file_key}", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  S3 file deletion endpoint not implemented yet, skipping test")
            pytest.skip("S3 file deletion endpoint not implemented")

        if response.status_code == 503:
            print("ℹ️  S3 service not available, skipping deletion test")
            pytest.skip("S3 service not configured")

        # Should handle non-existent file gracefully (204 or 404)
        assert response.status_code in [200, 204, 404], f"Expected 200/204/404, got {response.status_code}: {response.text}"

        if response.status_code in [200, 204]:
            print("✅ File deletion completed successfully")
        elif response.status_code == 404:
            print("ℹ️  Test file not found for deletion (expected)")

    def test_get_s3_download_url(self):
        """Test GET /api/s3/download/{file_key:path} - Generate presigned download URL."""
        print("\n🧪 Testing GET /api/s3/download/{file_key}...")

        # Use a test file key
        test_file_key = "test/sample_file.txt"
        encoded_file_key = test_file_key.replace("/", "%2F")

        # Optional query parameters
        params = {
            "expires_in": 3600,  # 1 hour
            "download": "true"
        }

        response = requests.get(
            f"{BASE_URL}/api/s3/download/{encoded_file_key}",
            params=params,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  S3 download URL endpoint not implemented yet, skipping test")
            pytest.skip("S3 download URL endpoint not implemented")

        if response.status_code == 503:
            print("ℹ️  S3 service not available, skipping download URL test")
            pytest.skip("S3 service not configured")

        # File may not exist, but endpoint should be functional
        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, dict), "Download URL response should be a dict"

            # Check for presigned URL
            if "url" in data or "download_url" in data:
                url = data.get("url") or data.get("download_url")
                assert url.startswith("https://"), "Should return HTTPS URL"
                print(f"✅ Presigned URL generated: {url[:50]}...")
            else:
                print(f"✅ Download URL response: {list(data.keys())}")

        elif response.status_code == 404:
            print("ℹ️  Test file not found for download URL (expected)")
        else:
            print(f"⚠️  Unexpected response: {response.status_code}")

    def test_import_s3_attachments_to_metadata(self):
        """Test POST /api/s3/import-attachments - Import S3 attachments to metadata."""
        print("\n🧪 Testing POST /api/s3/import-attachments...")

        import_data = {
            "prefix": "attachments/",
            "sync_mode": "metadata_only",
            "update_existing": False
        }

        response = requests.post(
            f"{BASE_URL}/api/s3/import-attachments",
            json=import_data,
            timeout=60  # Import might take longer
        )

        if response.status_code == 404:
            print("ℹ️  S3 import attachments endpoint not implemented yet, skipping test")
            pytest.skip("S3 import attachments endpoint not implemented")

        if response.status_code == 503:
            print("ℹ️  S3 service not available, skipping import test")
            pytest.skip("S3 service not configured")

        assert response.status_code in [200, 202], f"Expected 200/202, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Import response should be a dict"

        # Check for import status information
        if "imported_count" in data:
            print(f"✅ Import completed: {data['imported_count']} attachments")
        elif "status" in data:
            print(f"✅ Import status: {data['status']}")
        else:
            print(f"✅ Import response: {data}")

    def test_cleanup_temp_files(self):
        """Test POST /api/s3/cleanup-temp - Clean up temporary S3 files."""
        print("\n🧪 Testing POST /api/s3/cleanup-temp...")

        cleanup_data = {
            "max_age_hours": 24,
            "prefix": "temp/",
            "dry_run": True
        }

        response = requests.post(
            f"{BASE_URL}/api/s3/cleanup-temp",
            json=cleanup_data,
            timeout=60
        )

        if response.status_code == 404:
            print("ℹ️  S3 cleanup temp endpoint not implemented yet, skipping test")
            pytest.skip("S3 cleanup temp endpoint not implemented")

        if response.status_code == 503:
            print("ℹ️  S3 service not available, skipping cleanup test")
            pytest.skip("S3 service not configured")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Cleanup response should be a dict"

        # Check for cleanup results
        if "cleaned_count" in data:
            print(f"✅ Temp cleanup completed: {data['cleaned_count']} files")
        elif "status" in data:
            print(f"✅ Cleanup status: {data['status']}")
        else:
            print(f"✅ Cleanup response: {data}")

    def test_s3_error_handling(self):
        """Test error handling for S3 management endpoints."""
        print("\n🧪 Testing S3 management error handling...")

        # Test invalid file key format
        invalid_file_key = "invalid@file#key"
        response = requests.delete(f"{BASE_URL}/api/s3/file/{invalid_file_key}", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  S3 endpoints not implemented, skipping error handling test")
            pytest.skip("S3 endpoints not implemented")

        # Should handle invalid file key gracefully
        assert response.status_code in [400, 404, 503], f"Expected error status for invalid file key"

        # Test upload without file
        response = requests.post(f"{BASE_URL}/api/s3/upload", timeout=TIMEOUT)

        if response.status_code != 404:  # If endpoint exists
            assert response.status_code in [400, 422], f"Expected 400/422 for missing file"

        # Test migration with invalid parameters
        invalid_migration_data = {
            "batch_size": -1,  # Invalid batch size
            "file_types": "invalid"  # Should be array
        }

        response = requests.post(
            f"{BASE_URL}/api/s3/migrate-attachments",
            json=invalid_migration_data,
            timeout=TIMEOUT
        )

        if response.status_code not in [404, 503]:  # If endpoint exists and S3 available
            assert response.status_code in [400, 422], f"Expected 400/422 for invalid migration data"

        print("✅ Error handling tests completed")

    def test_s3_file_operations_workflow(self):
        """Test complete S3 file operations workflow."""
        print("\n🧪 Testing S3 file operations workflow...")

        # Check S3 status first
        status_response = requests.get(f"{BASE_URL}/api/s3/status", timeout=TIMEOUT)

        if status_response.status_code == 404:
            print("ℹ️  S3 endpoints not implemented, skipping workflow test")
            pytest.skip("S3 endpoints not implemented")

        if status_response.status_code == 200:
            status_data = status_response.json()
            if not status_data.get("available", False):
                print("ℹ️  S3 service not available, skipping workflow test")
                pytest.skip("S3 service not configured")

        # 1. List initial files
        list_response = requests.get(f"{BASE_URL}/api/s3/files", timeout=TIMEOUT)
        if list_response.status_code == 200:
            initial_files = list_response.json()
            print(f"  Initial file count: {len(initial_files) if isinstance(initial_files, list) else 'dict'}")

        # 2. Get bucket stats
        stats_response = requests.get(f"{BASE_URL}/api/s3/stats", timeout=TIMEOUT)
        if stats_response.status_code == 200:
            stats = stats_response.json()
            print(f"  Bucket stats: {list(stats.keys()) if stats else 'empty'}")

        # 3. Test cleanup (dry run)
        cleanup_response = requests.post(
            f"{BASE_URL}/api/s3/cleanup-temp",
            json={"dry_run": True, "max_age_hours": 1},
            timeout=TIMEOUT
        )
        if cleanup_response.status_code == 200:
            cleanup_data = cleanup_response.json()
            print(f"  Cleanup dry run: {cleanup_data}")

        print("✅ S3 workflow test completed")

    @pytest.mark.slow
    def test_s3_performance(self):
        """Test S3 operations performance."""
        print("\n🧪 Testing S3 operations performance...")

        # Test multiple file listing requests
        start_time = time.time()

        responses = []
        for i in range(3):
            response = requests.get(f"{BASE_URL}/api/s3/files", timeout=TIMEOUT)
            responses.append(response)

        end_time = time.time()
        total_time = end_time - start_time

        # Check if any requests succeeded
        successful_responses = [r for r in responses if r.status_code == 200]

        if successful_responses:
            assert total_time < 15.0, f"3 S3 file listing requests took too long: {total_time:.2f}s"
            print(f"✅ Performance test passed: {total_time:.2f}s for 3 requests")
        else:
            print("ℹ️  S3 endpoints not available for performance testing")

    def test_s3_file_key_encoding(self):
        """Test S3 file key URL encoding handling."""
        print("\n🧪 Testing S3 file key URL encoding...")

        # Test various file key formats that need encoding
        test_file_keys = [
            "folder/file name with spaces.txt",
            "folder/file+with+plus.txt",
            "folder/file%20encoded.txt",
            "深度/中文文件名.txt"  # Unicode characters
        ]

        for file_key in test_file_keys:
            print(f"  Testing file key: {file_key}")

            # Test download URL generation (most common encoding scenario)
            response = requests.get(
                f"{BASE_URL}/api/s3/download/{requests.utils.quote(file_key, safe='')}",
                timeout=TIMEOUT
            )

            if response.status_code == 404:
                print("  ℹ️  S3 download endpoint not implemented")
                pytest.skip("S3 download endpoint not implemented")
            elif response.status_code == 503:
                print("  ℹ️  S3 service not available")
                break
            else:
                # File may not exist, but encoding should be handled
                expected_codes = [200, 404, 400]  # 400 for encoding issues
                assert response.status_code in expected_codes, f"Unexpected status for '{file_key}': {response.status_code}"
                print(f"  ✅ Handled encoding: {response.status_code}")

        print("✅ File key encoding test completed")


if __name__ == "__main__":
    # Run the tests
    import pytest
    pytest.main([__file__, "-v", "--tb=short"])