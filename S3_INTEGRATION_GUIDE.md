# S3 Integration Guide

## Overview

AgentFlow now supports Amazon S3 cloud storage for all file operations including attachments, knowledge base files, and query results. This integration provides:

- **Durability**: Files stored in S3 with 99.999999999% (11 9's) durability
- **Scalability**: No local storage limits for file uploads
- **Performance**: Hybrid approach with local caching and S3 backup
- **Sharing**: Files accessible across multiple AgentFlow instances

## Architecture

### Hybrid Storage Strategy

AgentFlow uses a **hybrid storage approach**:

```
┌─────────────────┬─────────────────┬─────────────────┐
│   File Type     │   Local Storage │   S3 Storage    │
├─────────────────┼─────────────────┼─────────────────┤
│ Attachments     │ ✅ Performance  │ ✅ Durability   │
│ Knowledge Base  │ ✅ Fast Access  │ ✅ Backup       │
│ Query Results   │ ✅ Temp Cache   │ ✅ Persistence  │
│ Vector DBs      │ ✅ Only Local   │ ❌ Not Stored   │
│ Embeddings      │ ✅ Only Local   │ ❌ Not Stored   │
└─────────────────┴─────────────────┴─────────────────┘
```

### S3 Bucket Structure

```
your-bucket/
├── attachments/
│   ├── universal/{conversation_id}/
│   │   └── {file_id}_{original_name}
│   └── {agent_id}_{conversation_id}/
│       └── {file_id}_{original_name}
├── knowledge_bases/{kb_name}/
│   └── {filename}
├── query_results/
│   └── {uuid}.{format}
└── temp/
    └── {temporary_files}
```

## Setup & Configuration

### 1. AWS Credentials

Set the following environment variables in your `.env` file:

```bash
# Required S3 Configuration
AWS_ACCESS_KEY_ID=your_access_key_here
AWS_SECRET_ACCESS_KEY=your_secret_key_here
BUCKET=your-bucket-name

# Optional Configuration
AWS_REGION=us-east-1  # Defaults to us-east-1
```

### 2. AWS IAM Permissions

Your AWS user/role needs these S3 permissions:

```json
{
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Action": [
                "s3:GetObject",
                "s3:PutObject",
                "s3:DeleteObject",
                "s3:ListBucket",
                "s3:GetObjectMetadata"
            ],
            "Resource": [
                "arn:aws:s3:::your-bucket-name",
                "arn:aws:s3:::your-bucket-name/*"
            ]
        }
    ]
}
```

### 3. Boto3 Dependency

Boto3 is already installed in the virtual environment. If you need to install it separately:

```bash
pip install boto3
```

## Usage

### Automatic Integration

S3 integration works automatically once configured:

1. **File Uploads**: All new files are uploaded to both local storage and S3
2. **File Access**: System tries local files first, falls back to S3
3. **File Deletion**: Removes files from both local storage and S3
4. **Download Links**: Generates presigned URLs for direct S3 access

### API Behavior

#### Upload Attachment
```bash
# Files are automatically uploaded to S3 in addition to local storage
curl -X POST "http://localhost:8000/attachments" \
  -F "conversation_id=conv_123" \
  -F "file=@document.pdf"

# Response includes both local and S3 references
{
  "file_id": "abc-123-def",
  "original_name": "document.pdf",
  "file_type": ".pdf",
  // ... other metadata
}
```

#### Download Attachment
```bash
# System automatically serves from S3 if local file unavailable
curl "http://localhost:8000/attachments/{file_id}/download"

# Returns either:
# 1. Direct file response (if local file exists)
# 2. 302 redirect to S3 presigned URL (if only S3 copy exists)
```

### Programmatic Access

#### Using S3Service Directly

```python
from framework.services import ServiceRegistry

# Get S3 service
s3_service = ServiceRegistry.get('s3_service')

# Upload file
s3_key = await s3_service.upload_file(
    local_file_path="/path/to/file.pdf",
    file_type="attachments",
    "universal",
    "conversation_123",
    "file.pdf"
)

# Download file
local_path = await s3_service.download_file(s3_key)

# Generate presigned URL
download_url = s3_service.generate_presigned_url(s3_key, expiration=3600)

# Check if file exists
exists = await s3_service.file_exists(s3_key)

# Delete file
await s3_service.delete_file(s3_key)
```

## Benefits

### 1. **Reliability**
- Files persist even if local storage fails
- Automatic backup to cloud storage
- No data loss during server migrations

### 2. **Scalability**
- No local disk space limitations
- Handle large file uploads efficiently
- Support for multiple AgentFlow instances

### 3. **Performance**
- Local files served directly for speed
- S3 used only when needed (fallback)
- Presigned URLs for efficient downloads

### 4. **Cost Efficiency**
- Only store source files in S3 (not processed data)
- Local caching reduces S3 transfer costs
- Vector databases stay local for performance

## Migration & Compatibility

### Backward Compatibility

The S3 integration is **fully backward compatible**:

- Existing local files continue to work
- No changes needed to existing API calls
- Gradual migration as new files are uploaded

### Migrating Existing Files

To migrate existing files to S3, use the migration tool:

```python
# Example migration script (to be implemented)
from framework.services.s3_service import get_s3_service
from framework.attachments.ingestion import load_metadata

async def migrate_to_s3():
    s3_service = get_s3_service()
    metadata = load_metadata()
    
    for file_id, file_metadata in metadata["attachments"].items():
        if not file_metadata.get("s3_key"):
            # Upload existing file to S3
            # Update metadata with S3 key
            pass
```

## Troubleshooting

### S3 Service Not Available

If S3 credentials are missing or invalid:

```python
from framework.services import ServiceRegistry

# Check if S3 is available
if ServiceRegistry.has('s3_service'):
    print("S3 integration active")
else:
    print("S3 not available - using local storage only")
```

### Common Issues

1. **Invalid Credentials**: Check AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY
2. **Bucket Access**: Verify bucket exists and IAM permissions are correct
3. **Region Mismatch**: Ensure AWS_REGION matches your bucket region
4. **Network Issues**: Check internet connectivity for S3 access

### Logs

S3 operations are logged with these patterns:

```
INFO: S3Service initialized for bucket: your-bucket-name
INFO: Uploaded file to S3: attachments/universal/conv_123/file.pdf
WARNING: S3Service not available: Missing S3 configuration
ERROR: Error uploading file to S3: Access Denied
```

## Configuration Examples

### Development Setup

```bash
# .env file for development
AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE
AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY
BUCKET=agentflow-dev-files
AWS_REGION=us-east-1
```

### Production Setup

```bash
# .env file for production
AWS_ACCESS_KEY_ID=${AWS_ACCESS_KEY_ID}
AWS_SECRET_ACCESS_KEY=${AWS_SECRET_ACCESS_KEY}
BUCKET=agentflow-prod-files
AWS_REGION=us-west-2
```

## Security Considerations

1. **Credentials**: Never commit AWS credentials to git
2. **IAM**: Use minimal required permissions
3. **Bucket Policy**: Consider bucket-level access restrictions
4. **Presigned URLs**: Default expiration is 1 hour for security
5. **Encryption**: Enable S3 server-side encryption for sensitive files 