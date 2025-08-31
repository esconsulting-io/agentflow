# AI-Powered Document Processing

AgentFlow includes lightweight ML-powered document processing that extracts tables, headers, sections, and layout from documents **without requiring heavy model downloads or GPU setup**.

## 🎯 What It Does

### **Intelligent Content Extraction**
- **📊 Tables**: Extracts table structure, headers, and data relationships
- **📝 Layout Elements**: Identifies titles, headers, sections, figures, captions  
- **🔗 Document Structure**: Preserves reading order and content hierarchy
- **🎯 Enhanced Search**: Makes extracted elements fully searchable

### **Universal Format Support**
Works with all major document types:

| Format | Layout Detection | Table Extraction | Best For |
|--------|-----------------|------------------|----------|
| **PDF** | ✅ | ✅ | Reports, research papers, manuals |
| **PowerPoint** | ✅ | ✅ | Presentations, slide decks, proposals |
| **Excel** | ➖ | ✅ | Spreadsheets, financial data, datasets |
| **Word** | ✅ | ✅ | Documents, specifications, contracts |
| **HTML** | ✅ | ✅ | Web pages, documentation, wikis |
| **Text/Markdown** | ✅ | ➖ | Documentation, README files, notes |

## 🛠️ How to Use

### **1. Enable During Knowledge Base Creation**

#### **In the UI:**
1. Go to **Knowledge Bases** → **Create New**
2. Upload your documents
3. Expand **Advanced Settings**
4. Toggle **"AI-Powered Document Processing"**
5. Configure options:
   - **Layout Detection**: Extract titles, headers, sections
   - **Table Extraction**: Extract table structure and data  
   - **Confidence Threshold**: Quality control (0.6 recommended)

#### **Via API:**
```python
POST /api/knowledge_bases

{
  "name": "my_documents",
  "description": "Documents with ML processing",
  "enable_ml_processing": true,
  "enable_layout_detection": true, 
  "enable_table_extraction": true,
  "ml_confidence_threshold": 0.6,
  "files": [...]
}
```

### **2. Programmatic Usage**

```python
from framework.knowledge.knowledge_base import KnowledgeBase

# Create KB with ML processing
kb = KnowledgeBase(
    name="enhanced_docs",
    description="Documents with AI processing",
    source_paths=["presentation.pptx", "data.xlsx", "report.pdf"],
    enable_ml_processing=True,
    enable_layout_detection=True,
    enable_table_extraction=True,
    ml_confidence_threshold=0.7
)

await KnowledgeBase.register(kb, auto_initialize=True)
```

## 🔧 Installation

### **Install Required Libraries**
```bash
pip install unstructured[pdf] pdfplumber python-pptx openpyxl xlrd
```

### **Verify Installation**
```python
from framework.knowledge.ml.model_manager import ModelManager

manager = ModelManager()
info = manager.get_model_info()

print("Available libraries:")
for lib, available in info['lightweight_libraries'].items():
    status = "✅" if available else "❌" 
    print(f"  {lib}: {status}")
```

## 📊 Processing Examples

### **Example 1: PowerPoint Presentation**

**Input**: Quarterly review slides with financial tables

**Extracted Layout:**
- Slide 1: "Executive Summary" (Title)
- Slide 2: "Financial Performance" (Title)  
- Slide 3: "Key Metrics" (Title)
- Bullet points and content blocks

**Extracted Tables:**
```json
{
  "type": "table",
  "headers": ["Quarter", "Revenue", "Growth"],
  "data": [
    ["Q1", "$2.1M", "15%"],
    ["Q2", "$2.4M", "18%"]
  ],
  "source": "pptx",
  "confidence": 0.9
}
```

**Search Impact**: 
- Query: *"What was Q2 revenue?"* 
- **Before**: Generic text search
- **After**: Finds specific table cell with "$2.4M"

### **Example 2: Excel Spreadsheet**

**Input**: Product catalog with pricing data

**Extracted Structure:**
- Sheet 1: "Products" (150 rows, 8 columns)
- Headers: Product, Category, Price, Stock, Rating
- Data types detected: Text, Currency, Numbers, Decimals

**Search Enhancement**:
- Query: *"Show me electronics pricing"*
- **Before**: Basic text matching  
- **After**: Finds electronics category with structured pricing data

### **Example 3: PDF Report** 

**Input**: Research report with charts and data tables

**Extracted Elements:**
- Title: "Market Analysis 2024"
- Section headers: "Methodology", "Results", "Conclusions"
- 3 data tables with financial metrics
- Figure captions and references

**Enhanced Retrieval**:
- Query: *"What were the key findings?"*
- **Before**: Text search through entire document
- **After**: Prioritizes "Results" and "Conclusions" sections

## 🎯 Smart Processing by File Type

### **PowerPoint Processing**
```python
# Automatically extracts:
- Slide titles and layout names
- Bullet points and text content  
- Tables within slides
- Speaker notes (if present)
- Slide-by-slide organization
```

### **Excel Processing**  
```python
# Automatically extracts:
- Sheet names and structure
- Column headers and data types
- Table relationships
- Summary statistics for numeric columns
- Row/column dimensions
```

### **PDF Processing**
```python
# Automatically extracts:
- Page layout and structure
- Tables with proper formatting
- Headers, titles, and sections
- Figure and table captions
- Reading order preservation
```

## ⚙️ Configuration Options

### **Processing Modes**

| Setting | Description | When to Use |
|---------|-------------|-------------|
| **Layout Detection** | Extract document structure | Documents with clear sections, headers |
| **Table Extraction** | Extract tabular data | Files with data tables, spreadsheets |
| **High Confidence** (0.8+) | Only high-quality extractions | Critical data, production use |
| **Medium Confidence** (0.6) | Balanced extraction | General use (recommended) |
| **Low Confidence** (0.3-0.5) | Accept more extractions | Experimental, comprehensive coverage |

### **Per-Format Defaults**

The system automatically optimizes settings per file type:

```python
# PowerPoint: Layout + Tables (presentations need both)
enable_layout_detection = True
enable_table_extraction = True

# Excel: Tables Only (spreadsheets are primarily data)  
enable_layout_detection = False
enable_table_extraction = True

# Text/Markdown: Layout Only (structure matters)
enable_layout_detection = True
enable_table_extraction = False
```

## 🔍 Search Enhancement Details

### **Before ML Processing**
Standard text search across document content:
```
Query: "quarterly revenue data"
Results: Text chunks mentioning "quarterly" or "revenue"
Relevance: Based on keyword matching
```

### **After ML Processing**
Structure-aware search with extracted elements:
```
Query: "quarterly revenue data"  
Results: 
1. Extracted revenue tables (high relevance)
2. Financial performance sections (medium relevance)  
3. Related text mentions (low relevance)
Relevance: Based on content type + keyword matching
```

### **Metadata Enhancement**
Each processed document includes:
```json
{
  "ml_processing_applied": true,
  "ml_tables_extracted": 3,
  "ml_elements_extracted": 12,
  "layout_elements": {
    "Title": 4,
    "Table": 3, 
    "Text": 8,
    "Header": 2
  }
}
```

## 🚀 Performance & Resources

### **Resource Requirements**
- **CPU**: Standard Python processing (no GPU needed)
- **Memory**: ~50-100MB additional during processing
- **Storage**: No model caching (libraries handle everything)
- **Network**: No external API calls or downloads

### **Processing Speed**
- **Small files** (<1MB): +1-3 seconds
- **Medium files** (1-10MB): +3-8 seconds  
- **Large files** (10MB+): +8-15 seconds
- **Excel with many sheets**: Automatically limited to 1000 rows per sheet

### **Graceful Degradation**
If ML libraries aren't installed:
- ✅ Knowledge base creation continues normally
- ✅ All existing functionality preserved
- ⚠️ Warning logged about missing capabilities
- 🔄 Falls back to standard text extraction

## 🧪 Testing

### **Run ML Integration Tests**
```bash
# Complete integration test suite
python agentflow/tests/integration/test_ml_document_processing.py

# Quick validation
python agentflow/examples/lightweight_ml_demo.py

# Unit tests for ML components
python agentflow/tests/knowledge/test_ml_integration.py
```

### **Manual Testing**
1. Create a KB with sample documents
2. Enable ML processing in Advanced Settings  
3. Search for table-specific queries like "revenue data"
4. Compare results with/without ML processing

## 🔗 Related Documentation

- **[Knowledge Base Guide](README.md)** - General KB creation and management
- **[API Documentation](API_ENDPOINTS.md)** - Complete API reference
- **[ML Implementation Details](../framework/knowledge/ml/README.md)** - Technical implementation details

## 📈 Future Enhancements

While this implementation focuses on lightweight extraction, the architecture supports future enhancements:

- **Cloud API Integration**: AWS Textract, Google Document AI
- **Specialized Models**: Domain-specific table/form extraction  
- **Quality Scoring**: Enhanced confidence metrics
- **Visual Elements**: Image and diagram analysis

The current implementation provides enterprise-grade document understanding with consumer-grade simplicity!
