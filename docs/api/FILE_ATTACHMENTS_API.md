# File Attachments API Documentation

## Overview

The File Attachments API provides comprehensive functionality for uploading, managing, and utilizing files within AgentFlow conversations. This system supports direct file context injection for enhanced AI interactions.

## Supported File Types

| Extension | Type | Parser | Description |
|-----------|------|--------|-------------|
| `.txt` | Text | TextFileParser | Plain text documents |
| `.json` | JSON | JSONFileParser | JSON data files |
| `.csv` | CSV | CSVFileParser | Comma-separated values |
| `.pdf` | PDF | PDFFileParser | Portable Document Format |
| `.docx` | Word | DOCXFileParser | Microsoft Word documents |
| `.xlsx` | Excel | XLSXFileParser | Microsoft Excel spreadsheets |
| `.jpg`, `.jpeg` | Image | ImageFileParser | JPEG images |
| `.png` | Image | ImageFileParser | PNG images |
| `.webp` | Image | ImageFileParser | WebP images |

## Architecture

### File Storage Structure
```
uploads/attachments/{agent_id}/{file_id}
uploads/attachments/{agent_id}/{file_id}.metadata.json
```

### Processing Pipeline
1. **Upload** → File validation and storage
2. **Parse** → Content extraction using modular parsers
3. **Analyze** → Token estimation and summary generation
4. **Store** → Metadata persistence and indexing
5. **Retrieve** → Context assembly for AI interactions

## API Endpoints

### 1. Upload File Attachment

**Endpoint**: `POST /agents/{agent_id}/attachments`

**Description**: Upload a file and process it for use in conversations.

**Request**:
```http
POST /agents/{agent_id}/attachments
Content-Type: multipart/form-data

Form Data:
  file: [binary file data]
  conversation_id: string (required)
```

**Response**:
```json
{
  "file_id": "att_7d4f8a9b2c1e",
  "original_name": "business_plan.pdf",
  "file_type": ".pdf",
  "file_size": 2485760,
  "estimated_tokens": 5420,
  "summary": "Comprehensive business plan for Q1 2024 including market analysis and financial projections",
  "uploaded_at": "2024-01-15T14:30:25.123Z"
}
```

**Status Codes**:
- `200 OK` - File uploaded successfully
- `400 Bad Request` - Invalid file type or missing required fields
- `413 Payload Too Large` - File exceeds size limit
- `422 Unprocessable Entity` - File validation failed

### 2. List File Attachments

**Endpoint**: `GET /agents/{agent_id}/attachments`

**Description**: Retrieve a list of file attachments with optional filtering.

**Query Parameters**:
- `conversation_id` (optional) - Filter by conversation
- `file_type` (optional) - Filter by file extension (e.g., ".pdf")
- `query` (optional) - Search in filenames and summaries
- `limit` (optional) - Maximum number of results (default: 50)

**Request**:
```http
GET /agents/{agent_id}/attachments?conversation_id=chat_001&file_type=.pdf&query=business&limit=10
```

**Response**:
```json
{
  "attachments": [
    {
      "file_id": "att_7d4f8a9b2c1e",
      "original_name": "business_plan.pdf",
      "file_type": ".pdf",
      "file_size": 2485760,
      "estimated_tokens": 5420,
      "summary": "Comprehensive business plan for Q1 2024",
      "uploaded_at": "2024-01-15T14:30:25.123Z"
    }
  ],
  "total_count": 1,
  "query_params": {
    "agent_id": "agent_123",
    "conversation_id": "chat_001",
    "file_type": ".pdf", 
    "query": "business",
    "limit": 10
  }
}
```

**Status Codes**:
- `200 OK` - Success
- `404 Not Found` - Agent not found

### 3. Get Attachment Details

**Endpoint**: `GET /agents/{agent_id}/attachments/{file_id}`

**Description**: Retrieve detailed information about a specific file attachment including parsed content.

**Request**:
```http
GET /agents/{agent_id}/attachments/{file_id}
```

**Response**:
```json
{
  "file_id": "att_7d4f8a9b2c1e",
  "original_name": "business_plan.pdf",
  "file_type": ".pdf",
  "file_size": 2485760,
  "estimated_tokens": 5420,
  "summary": "Comprehensive business plan for Q1 2024 including market analysis and financial projections",
  "uploaded_at": "2024-01-15T14:30:25.123Z",
  "parsed_content": "BUSINESS PLAN 2024\n\nExecutive Summary...",
  "metadata": {
    "page_count": 25,
    "word_count": 4800,
    "language": "en"
  }
}
```

**Status Codes**:
- `200 OK` - Success
- `404 Not Found` - File or agent not found

### 4. Update Attachment Metadata

**Endpoint**: `PUT /agents/{agent_id}/attachments/{file_id}`

**Description**: Update attachment metadata such as conversation association.

**Request**:
```http
PUT /agents/{agent_id}/attachments/{file_id}
Content-Type: application/json

{
  "conversation_id": "new_conversation_id"
}
```

**Response**:
```json
{
  "success": true,
  "message": "Attachment metadata updated successfully",
  "file_id": "att_7d4f8a9b2c1e"
}
```

**Status Codes**:
- `200 OK` - Success
- `404 Not Found` - File or agent not found
- `422 Unprocessable Entity` - Invalid update data

### 5. Delete Attachment

**Endpoint**: `DELETE /agents/{agent_id}/attachments/{file_id}`

**Description**: Permanently delete a file attachment and its associated data.

**Request**:
```http
DELETE /agents/{agent_id}/attachments/{file_id}
```

**Response**:
```json
{
  "success": true,
  "message": "File attachment deleted successfully",
  "file_id": "att_7d4f8a9b2c1e"
}
```

**Status Codes**:
- `200 OK` - Success
- `404 Not Found` - File or agent not found

## Chat Integration

### Using Attachments in Conversations

File attachments can be included in chat messages using the `attachment_ids` field:

```http
POST /agent/{agent_id}/run
Content-Type: application/json

{
  "message": "Please analyze the attached business plan and provide feedback",
  "conversation_id": "chat_001",
  "message_id": "msg_abc123",
  "attachment_ids": ["att_7d4f8a9b2c1e", "att_9f2e1b8d4a7c"],
  "conversation_history": [],
  "verbose": true
}
```

### Context Assembly

When attachments are included in a chat request:

1. **File Retrieval**: Files are loaded from storage
2. **Content Assembly**: Parsed content is assembled into context
3. **Token Management**: Total tokens are calculated and managed
4. **LLM Integration**: Context is injected into the LLM prompt

## File Management Tools

### SearchFilesTool

Allows agents to search for uploaded files:

```python
tool_result = agent.call_tool("search_files", {
    "conversation_id": "chat_001",
    "file_type": ".pdf",
    "query": "business plan"
})
```

### ReadFileTool

Allows agents to read file contents:

```python
tool_result = agent.call_tool("read_file", {
    "file_id": "att_7d4f8a9b2c1e"
})
```

## Error Handling

### Common Error Responses

**Unsupported File Type**:
```json
{
  "detail": "Unsupported file type: .exe. Supported types: .txt, .json, .csv, .pdf, .docx, .xlsx, .jpg, .jpeg, .png, .webp",
  "status_code": 400
}
```

**File Too Large**:
```json
{
  "detail": "File size exceeds maximum limit of 50MB",
  "status_code": 413
}
```

**File Not Found**:
```json
{
  "detail": "File attachment not found",
  "status_code": 404
}
```

**Parsing Error**:
```json
{
  "detail": "Failed to parse file: Invalid JSON format",
  "status_code": 422
}
```

## Security Considerations

### File Validation
- File type validation based on extension and MIME type
- File size limits (default: 50MB)
- Content scanning for malicious content
- Sanitization of file names and metadata

### Access Control
- Files are scoped to specific agents
- Conversation-based access control
- No cross-agent file access
- Secure file storage with proper permissions

### Data Privacy
- Files are stored locally within the agent's workspace
- No external file sharing
- Automatic cleanup options
- Metadata encryption options

## Performance Considerations

### File Size Limits
- **Text files**: Up to 50MB
- **Images**: Up to 20MB
- **Documents**: Up to 50MB
- **Spreadsheets**: Up to 100MB

### Processing Times
- **Text files**: < 1 second
- **Images**: 1-3 seconds
- **PDFs**: 2-10 seconds (depending on size/complexity)
- **Office documents**: 3-15 seconds

### Token Estimation
Token counts are estimated during upload to help with:
- Context window management
- Cost estimation
- Performance optimization

### Concurrent Processing
- Multiple files can be uploaded simultaneously
- Parallel parsing for improved performance
- Queue management for large file batches

## Examples

### Complete File Upload Workflow

```bash
# 1. Upload file
curl -X POST \
  "http://localhost:8000/agents/agent_123/attachments" \
  -H "Content-Type: multipart/form-data" \
  -F "file=@business_plan.pdf" \
  -F "conversation_id=chat_001"

# Response: {"file_id": "att_7d4f8a9b2c1e", ...}

# 2. Use in conversation
curl -X POST \
  "http://localhost:8000/agent/agent_123/run" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Summarize the business plan",
    "conversation_id": "chat_001",
    "attachment_ids": ["att_7d4f8a9b2c1e"]
  }'

# 3. List all files
curl "http://localhost:8000/agents/agent_123/attachments?conversation_id=chat_001"

# 4. Get file details
curl "http://localhost:8000/agents/agent_123/attachments/att_7d4f8a9b2c1e"

# 5. Delete file
curl -X DELETE \
  "http://localhost:8000/agents/agent_123/attachments/att_7d4f8a9b2c1e"
```

### Frontend Integration

```typescript
// Upload file
const formData = new FormData()
formData.append('file', fileInput.files[0])
formData.append('conversation_id', 'chat_001')

const uploadResponse = await fetch(`/agents/${agentId}/attachments`, {
  method: 'POST',
  body: formData
})

const fileData = await uploadResponse.json()

// Use in chat
const chatResponse = await fetch(`/agent/${agentId}/run`, {
  method: 'POST',
  headers: { 'Content-Type': 'application/json' },
  body: JSON.stringify({
    message: 'Analyze this document',
    conversation_id: 'chat_001',
    attachment_ids: [fileData.file_id]
  })
})
```

## Best Practices

### File Organization
- Use descriptive conversation IDs
- Group related files in the same conversation
- Regular cleanup of unused files

### Performance Optimization
- Upload files before starting conversations
- Use appropriate file formats (prefer text over images for text content)
- Monitor token usage and file sizes

### Error Handling
- Always check file upload responses
- Implement retry logic for network failures
- Provide user feedback for file processing status

### Security
- Validate file types on both client and server
- Implement file size limits
- Scan files for malicious content
- Use secure file storage practices 