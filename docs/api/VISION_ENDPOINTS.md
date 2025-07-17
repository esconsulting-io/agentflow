# Vision API Endpoints

## 🎯 **Overview**

AgentFlow automatically detects image attachments and uses vision-capable models (GPT-4o, GPT-4o-mini, GPT-4-turbo) for enhanced image analysis.

## 📡 **Chat Endpoint with Vision**

### **POST** `/agent/{agent_id}/chat`

Send messages with image attachments for vision analysis.

#### **Request Parameters**

```json
{
  "message": "What do you see in this image?",
  "conversation_id": "uuid-required",
  "message_id": "uuid-required", 
  "attachment_ids": ["image-upload-id-1", "doc-id-2"],
  "image_detail": "auto",
  "model_override": "gpt-4o",
  "stream": true
}
```

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `message` | string | ✅ | Text prompt for analysis |
| `conversation_id` | string | ✅ | Conversation UUID |
| `message_id` | string | ✅ | Message UUID |
| `attachment_ids` | array | ❌ | Array of uploaded file IDs |
| `image_detail` | string | ❌ | `"auto"`, `"low"`, `"high"` (default: `"auto"`) |
| `model_override` | string | ❌ | Force specific model |
| `stream` | boolean | ❌ | Enable streaming (default: `true`) |

## 🔍 **Usage Examples**

### **1. Basic Image Analysis**

```bash
curl -X POST "http://localhost:8000/agent/MasterAgent/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Describe what you see in this image",
    "conversation_id": "conv-123",
    "message_id": "msg-456",
    "attachment_ids": ["img-upload-789"],
    "stream": false
  }'
```

**Response:**
```json
{
  "events": [
    {
      "type": "content",
      "content": "I can see a beautiful sunset over mountains with orange and purple hues in the sky...",
      "metadata": {
        "model_used": "gpt-4o",
        "vision_enabled": true,
        "images_processed": 1
      }
    }
  ]
}
```

### **2. High-Detail Chart Analysis**

```bash
curl -X POST "http://localhost:8000/agent/MasterAgent/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Extract all data points from this chart",
    "conversation_id": "conv-123", 
    "message_id": "msg-457",
    "attachment_ids": ["chart-upload-101"],
    "image_detail": "high",
    "stream": false
  }'
```

### **3. Multiple Images**

```bash
curl -X POST "http://localhost:8000/agent/MasterAgent/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Compare these two screenshots and identify differences",
    "conversation_id": "conv-123",
    "message_id": "msg-458", 
    "attachment_ids": ["screenshot1-id", "screenshot2-id"],
    "image_detail": "high",
    "stream": true
  }'
```

### **4. Mixed Content (Images + Documents)**

```bash
curl -X POST "http://localhost:8000/agent/MasterAgent/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Compare the document requirements with the UI mockup",
    "conversation_id": "conv-123",
    "message_id": "msg-459",
    "attachment_ids": ["requirements-doc-id", "mockup-image-id"],
    "stream": false
  }'
```

### **5. Image URL Support**

```bash
curl -X POST "http://localhost:8000/agent/MasterAgent/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Analyze this remote image",
    "conversation_id": "conv-123",
    "message_id": "msg-460",
    "attachment_ids": ["url-attachment-id"],
    "image_detail": "auto",
    "stream": false
  }'
```

## 🔄 **Automatic Behavior**

### **Vision Model Auto-Selection**
- System **detects** image attachments automatically
- **Switches** to `gpt-4o` if no model specified
- **Warns** if specified model lacks vision support
- **Preserves** conversation context across turns

### **Detail Level Auto-Detection**
When `image_detail: "auto"`:
- **High detail** for images >1024px or <500KB
- **Low detail** for smaller/larger images
- **Optimizes** cost vs. quality automatically

## 📊 **Response Formats**

### **Streaming Response** (`stream: true`)
```
data: {"type": "start", "content": "Analyzing image...", "timestamp": "..."}
data: {"type": "content", "content": "I can see", "timestamp": "..."}  
data: {"type": "content", "content": " a detailed chart", "timestamp": "..."}
data: {"type": "end", "content": "Analysis complete", "timestamp": "..."}
```

### **Non-Streaming Response** (`stream: false`)
```json
{
  "events": [
    {
      "type": "start",
      "content": "Analyzing image...",
      "timestamp": "2024-01-15T10:30:00Z"
    },
    {
      "type": "content", 
      "content": "I can see a detailed chart showing quarterly sales data...",
      "timestamp": "2024-01-15T10:30:05Z"
    },
    {
      "type": "end",
      "content": "Analysis complete",
      "timestamp": "2024-01-15T10:30:10Z"
    }
  ]
}
```

## ⚠️ **Error Responses**

### **Vision Model Warning**
```json
{
  "warning": "Model 'gpt-4' does not support vision. Auto-switched to 'gpt-4o'",
  "model_used": "gpt-4o"
}
```

### **Image Processing Error**
```json
{
  "error": "Image file too large: 25MB (max: 20MB)",
  "code": "IMAGE_TOO_LARGE"
}
```

### **Unsupported Format**
```json
{
  "error": "Unsupported image format: .bmp",
  "supported_formats": ["jpg", "jpeg", "png", "webp", "gif"]
}
```

## 🔧 **Image Detail Levels**

| Level | Use Case | Cost | Speed |
|-------|----------|------|-------|
| `"low"` | General photos, quick overview | Lower | Faster |
| `"high"` | Charts, text, detailed analysis | Higher | Slower |
| `"auto"` | System optimizes automatically | Variable | Balanced |

## 📝 **Best Practices**

### **Prompting**
```bash
# ✅ Good - Specific and clear
"Extract the data from this sales chart and format as JSON"

# ✅ Good - Multi-step analysis  
"Describe the UI layout, then identify any usability issues"

# ❌ Avoid - Too vague
"What is this?"
```

### **Detail Selection**
```bash
# Use "high" for text/data extraction
"image_detail": "high"

# Use "low" for general scene description
"image_detail": "low" 

# Use "auto" for general use cases
"image_detail": "auto"
```

### **Performance**
- Upload images at **optimal resolution** (not unnecessarily large)
- Use **appropriate detail level** for your use case
- Consider **batching** multiple related images in one request

## 🧪 **Testing**

### **Test Image Analysis**
```bash
# Upload test image first
curl -X POST "http://localhost:8000/agent/MasterAgent/attachments" \
  -F "file=@test-image.jpg"

# Then analyze it
curl -X POST "http://localhost:8000/agent/MasterAgent/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "What colors are in this image?",
    "conversation_id": "test-conv",
    "message_id": "test-msg",
    "attachment_ids": ["returned-upload-id"],
    "stream": false
  }'
``` 