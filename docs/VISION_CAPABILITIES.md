# Vision Capabilities Documentation

## 🎯 **Overview**

AgentFlow provides comprehensive vision capabilities powered by OpenAI's multimodal models (GPT-4o, GPT-4o-mini, GPT-4-turbo). The system automatically detects image attachments and seamlessly switches to vision-capable models for enhanced image analysis.

## 🚀 **Quick Start**

### **Basic Image Analysis**
```python
# Send a message with an image attachment
response = await agent.run(
    input="What do you see in this image?",
    attachment_ids=["image-upload-id"]
)
```

### **Using Vision through API**
```bash
curl -X POST "http://localhost:8000/agent/MasterAgent/chat" \
  -H "Content-Type: application/json" \
  -d '{
    "message": "Analyze this screenshot and explain what it shows",
    "conversation_id": "conv-123",
    "message_id": "msg-456", 
    "attachment_ids": ["uploaded-image-id"],
    "image_detail": "high"
  }'
```

## 🔧 **Vision Models**

### **Supported Models**
- **GPT-4o** (Default) - Full multimodal capabilities
- **GPT-4o-mini** - Lightweight multimodal model
- **GPT-4-turbo** - Vision + text capabilities
- **GPT-4-vision-preview** - Early vision model

### **Text-Only Models**
- **GPT-4** (base) - No vision support
- **GPT-3.5-turbo** - No vision support

### **Auto Model Selection**
The system automatically:
1. **Detects** image attachments in requests
2. **Switches** to `gpt-4o` if no model specified
3. **Warns** if specified model doesn't support vision
4. **Maintains** multi-turn conversations with vision context

## 📸 **Supported Image Formats**

### **File Formats**
- **JPEG** (`.jpg`, `.jpeg`)
- **PNG** (`.png`)
- **WebP** (`.webp`)
- **GIF** (`.gif`)

### **Input Methods**
- **File Upload** - Base64 encoded images
- **URLs** - Direct image URLs (coming soon)
- **Mixed Content** - Images + text documents

### **Size Limits**
- **Max Size**: 20MB per image
- **Recommended**: Under 5MB for optimal performance

## ⚙️ **Detail Level Control**

### **Detail Levels**
```python
# High detail - better for complex images, charts, text
image_detail = "high"

# Low detail - faster processing, general scenes  
image_detail = "low"

# Auto - system determines optimal level
image_detail = "auto"  # Default
```

### **Auto Detail Logic**
- **High Detail** for:
  - Images > 1024x1024 pixels
  - Files < 500KB (likely simple images)
  - Complex charts, diagrams, text-heavy images
- **Low Detail** for:
  - Smaller images
  - Larger file sizes
  - General photographs

## 🔀 **Multi-Turn Conversations**

Vision models handle mixed conversations seamlessly:

```python
# Turn 1: Image analysis
await agent.run("What's in this image?", attachment_ids=["img1"])

# Turn 2: Text-only follow-up (same model continues)
await agent.run("What colors are prominent?")

# Turn 3: Another image (same conversation)
await agent.run("Compare this to the previous image", attachment_ids=["img2"])
```

## 🏗️ **Architecture**

### **Vision Module Structure**
```
framework/vision/
├── __init__.py              # Clean exports
├── types.py                 # Types & constants
├── models.py                # Model detection
├── image_utils.py           # Image processing
└── message_formatter.py     # Message creation
```

### **Key Components**

#### **Model Detection**
```python
from framework.vision import supports_vision_model, get_default_vision_model

# Check model capabilities
if supports_vision_model("gpt-4o"):
    model = "gpt-4o"
else:
    model = get_default_vision_model()
```

#### **Image Processing**
```python
from framework.vision import ImageProcessor

processor = ImageProcessor()
size = processor.get_size("image.jpg")          # (width, height)
mime_type = processor.get_mime_type("image.jpg") # "image/jpeg"
detail = processor.determine_detail("image.jpg") # "high" or "low"
```

#### **Message Formatting**
```python
from framework.vision import create_vision_message

# Create OpenAI-compatible vision message
content = create_vision_message(
    text="Analyze this image",
    file_contents=file_attachments,
    has_vision_model=True,
    image_detail="auto"
)
```

## 📊 **API Reference**

### **Chat Endpoint Parameters**
```json
{
  "message": "Text prompt",
  "attachment_ids": ["image-id-1", "doc-id-2"],
  "image_detail": "auto|low|high",
  "model_override": "gpt-4o",
  "conversation_id": "required-uuid",
  "message_id": "required-uuid"
}
```

### **Response Format**
Vision responses follow the same streaming format as text:
```json
{
  "type": "content",
  "content": "I can see a sunset over mountains...",
  "metadata": {
    "model_used": "gpt-4o",
    "vision_enabled": true,
    "images_processed": 1
  }
}
```

## 💡 **Best Practices**

### **Image Quality**
- Use **high resolution** for detailed analysis
- Ensure **good lighting** and **clear focus**
- **Crop** images to relevant content when possible

### **Prompting**
- Be **specific** about what you want analyzed
- Ask about **specific elements** (text, objects, colors)
- Use **follow-up questions** to dig deeper

### **Performance**
- Use `"low"` detail for **quick overviews**
- Use `"high"` detail for **detailed analysis**
- Let `"auto"` handle **general use cases**

## 🔍 **Examples**

### **Chart Analysis**
```python
await agent.run(
    "Extract the data from this chart and summarize the trends",
    attachment_ids=["chart-image-id"],
    image_detail="high"  # Better for text/data extraction
)
```

### **Screenshot Analysis**
```python
await agent.run(
    "What UI issues do you see in this screenshot?",
    attachment_ids=["screenshot-id"],
    image_detail="high"  # Better for UI details
)
```

### **Photo Description**
```python
await agent.run(
    "Describe this photo in detail",
    attachment_ids=["photo-id"],
    image_detail="auto"  # Let system decide
)
```

### **Mixed Content Analysis**
```python
await agent.run(
    "Compare the document with the image and summarize differences",
    attachment_ids=["doc-id", "image-id"],
    image_detail="auto"
)
```

## 🛠️ **Testing**

Run vision tests:
```bash
# All vision tests
python -m pytest tests/core/test_vision_functionality.py -v

# Specific test class
python -m pytest tests/core/test_vision_functionality.py::TestVisionModelDetection -v

# Test with coverage
python -m pytest tests/core/test_vision_functionality.py --cov=framework.vision
```

## 🚨 **Troubleshooting**

### **Common Issues**

**"Location not found" errors:**
- Check image file exists and is accessible
- Verify image format is supported
- Ensure file size under 20MB limit

**"Model doesn't support vision" warnings:**
- System auto-switches to vision model
- Or manually specify `model_override: "gpt-4o"`

**Poor analysis quality:**
- Try `image_detail: "high"` for complex images
- Ensure image resolution is adequate
- Check image is clear and well-lit

### **Debug Information**
Enable debug logging to see vision processing details:
```python
import logging
logging.getLogger("framework.vision").setLevel(logging.DEBUG)
```

## 📈 **Roadmap**

- ✅ **File Upload Support** - Base64 encoded images
- ✅ **Auto Model Selection** - Seamless vision model switching  
- ✅ **Detail Level Control** - Optimize for use case
- ✅ **Multi-Image Support** - Multiple images per message
- 🔄 **URL Support** - Direct image URLs (in development)
- 🔄 **Video Support** - Frame extraction and analysis
- 🔄 **OCR Enhancement** - Specialized text extraction 