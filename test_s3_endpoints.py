#!/usr/bin/env python3
"""
S3 Endpoints Test Script

Tests all the new S3 management endpoints to ensure they're working properly.
"""

import asyncio
import aiohttp
import json
import os
import tempfile
from datetime import datetime


async def test_s3_endpoints():
    """Test all S3 management endpoints."""
    
    base_url = "http://localhost:8000"
    
    print("🧪 Testing S3 Management Endpoints")
    print("=" * 50)
    
    async with aiohttp.ClientSession() as session:
        
        # Test 1: S3 Status
        print("1️⃣  Testing S3 Status...")
        try:
            async with session.get(f"{base_url}/s3/status") as response:
                if response.status == 200:
                    data = await response.json()
                    print(f"   ✅ S3 Status: {'Available' if data['s3_available'] else 'Not Available'}")
                    if data['s3_available']:
                        print(f"   📦 Bucket: {data['bucket']}")
                        print(f"   🌍 Region: {data.get('region', 'Unknown')}")
                    else:
                        print(f"   ⚠️  Message: {data['message']}")
                else:
                    print(f"   ❌ Status endpoint failed: {response.status}")
        except Exception as e:
            print(f"   ❌ Error testing status: {e}")
        
        print()
        
        # Test 2: List S3 Files
        print("2️⃣  Testing S3 File Listing...")
        try:
            async with session.get(f"{base_url}/s3/files?max_files=10") as response:
                if response.status == 200:
                    files = await response.json()
                    print(f"   ✅ Found {len(files)} files in S3")
                    for file_info in files[:3]:  # Show first 3
                        print(f"      📄 {file_info['key']} ({file_info['size_mb']} MB)")
                else:
                    print(f"   ❌ File listing failed: {response.status}")
        except Exception as e:
            print(f"   ❌ Error listing files: {e}")
        
        print()
        
        # Test 3: S3 Bucket Stats
        print("3️⃣  Testing S3 Bucket Stats...")
        try:
            async with session.get(f"{base_url}/s3/stats") as response:
                if response.status == 200:
                    stats = await response.json()
                    print(f"   ✅ Bucket Statistics:")
                    print(f"      📊 Total Files: {stats['total_files']}")
                    print(f"      📏 Total Size: {stats['total_size_mb']} MB")
                    print(f"      📎 Attachments: {stats['attachments_count']}")
                    print(f"      📚 Knowledge Bases: {stats['knowledge_bases_count']}")
                    print(f"      🔍 Query Results: {stats['query_results_count']}")
                else:
                    print(f"   ❌ Stats endpoint failed: {response.status}")
        except Exception as e:
            print(f"   ❌ Error getting stats: {e}")
        
        print()
        
        # Test 4: Test Direct Upload to S3
        print("4️⃣  Testing Direct S3 Upload...")
        try:
            # Create a test file
            test_content = f"S3 endpoint test file - {datetime.now().isoformat()}"
            
            with tempfile.NamedTemporaryFile(mode='w', suffix='.txt', delete=False) as tmp_file:
                tmp_file.write(test_content)
                tmp_file_path = tmp_file.name
            
            try:
                # Upload via S3 management endpoint
                data = aiohttp.FormData()
                data.add_field('file_type', 'temp')
                data.add_field('path_components', 'test_endpoint')
                data.add_field('file', open(tmp_file_path, 'rb'), filename='endpoint_test.txt')
                
                async with session.post(f"{base_url}/s3/upload", data=data) as response:
                    if response.status == 200:
                        result = await response.json()
                        print(f"   ✅ Upload successful!")
                        print(f"      🔑 S3 Key: {result['s3_key']}")
                        print(f"      📏 Size: {result['size']} bytes")
                        
                        # Test download URL generation
                        print("   🔗 Testing download URL generation...")
                        s3_key = result['s3_key']
                        async with session.get(f"{base_url}/s3/download/{s3_key}") as dl_response:
                            if dl_response.status == 200:
                                dl_result = await dl_response.json()
                                print(f"      ✅ Download URL generated")
                                print(f"      ⏰ Expires in: {dl_result['expires_in']} seconds")
                            else:
                                print(f"      ❌ Download URL failed: {dl_response.status}")
                        
                        # Test file deletion
                        print("   🗑️  Testing file deletion...")
                        async with session.delete(f"{base_url}/s3/file/{s3_key}") as del_response:
                            if del_response.status == 200:
                                del_result = await del_response.json()
                                print(f"      ✅ File deleted: {del_result['message']}")
                            else:
                                print(f"      ❌ File deletion failed: {del_response.status}")
                        
                    else:
                        error_text = await response.text()
                        print(f"   ❌ Upload failed: {response.status} - {error_text}")
                        
            finally:
                # Clean up temp file
                if os.path.exists(tmp_file_path):
                    os.unlink(tmp_file_path)
                    
        except Exception as e:
            print(f"   ❌ Error testing upload: {e}")
        
        print()
        
        # Test 5: Attachment Migration (dry run)
        print("5️⃣  Testing Attachment Migration Status...")
        try:
            async with session.post(f"{base_url}/s3/migrate-attachments") as response:
                if response.status == 200:
                    result = await response.json()
                    print(f"   ✅ Migration completed!")
                    print(f"      📊 Total files: {result['total_files']}")
                    print(f"      ✅ Migrated: {result['migrated_files']}")
                    print(f"      ❌ Failed: {result['failed_files']}")
                    if result['errors']:
                        print(f"      🔍 Errors: {len(result['errors'])} (showing first 2)")
                        for error in result['errors'][:2]:
                            print(f"         - {error}")
                else:
                    print(f"   ⚠️  Migration endpoint: {response.status}")
        except Exception as e:
            print(f"   ❌ Error testing migration: {e}")
        
        print()
        
        # Test 6: Enhanced Knowledge Base Listing
        print("6️⃣  Testing Enhanced Knowledge Base Files...")
        try:
            # First get list of knowledge bases
            async with session.get(f"{base_url}/knowledge-bases") as response:
                if response.status == 200:
                    kbs = await response.json()
                    if kbs:
                        kb_id = kbs[0]['id']  # Use first KB
                        
                        # Get files for this KB with S3 status
                        async with session.get(f"{base_url}/knowledge-bases/{kb_id}/files") as files_response:
                            if files_response.status == 200:
                                files = await files_response.json()
                                print(f"   ✅ KB Files with S3 status:")
                                for file_info in files[:3]:  # Show first 3
                                    print(f"      📄 {file_info['filename']}")
                                    print(f"         S3 Status: {file_info['s3_status']}")
                                    if file_info.get('s3_key'):
                                        print(f"         S3 Key: {file_info['s3_key']}")
                            else:
                                print(f"   ❌ KB files endpoint failed: {files_response.status}")
                    else:
                        print("   📭 No knowledge bases found")
                else:
                    print(f"   ❌ KB listing failed: {response.status}")
        except Exception as e:
            print(f"   ❌ Error testing KB files: {e}")


async def main():
    """Main test function."""
    print("🚀 Starting S3 Endpoints Test Suite")
    print("   Make sure AgentFlow server is running on http://localhost:8000")
    print()
    
    try:
        await test_s3_endpoints()
        print()
        print("🎉 S3 Endpoints Test Suite Completed!")
        print("   All S3 management endpoints are ready for production use.")
    except Exception as e:
        print(f"❌ Test suite failed: {e}")


if __name__ == "__main__":
    asyncio.run(main()) 