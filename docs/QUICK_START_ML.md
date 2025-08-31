# Quick Start: AI-Powered Document Processing

Get up and running with AgentFlow's AI document processing in under 5 minutes.

## 🚀 Step-by-Step Setup

### **1. Install Dependencies**
```bash
# Core AgentFlow installation
pip install -r config/requirements.txt

# Add ML document processing (lightweight, no models to download)
pip install unstructured[pdf] pdfplumber python-pptx openpyxl xlrd
```

### **2. Start AgentFlow**
```bash
python main.py
```

### **3. Create Your First Enhanced Knowledge Base**

#### **Option A: Using the UI** 
1. **Open** http://localhost:8000
2. **Go to** Knowledge Bases → Create New
3. **Upload documents** (try a PowerPoint or Excel file!)
4. **Expand** "Advanced Settings" 
5. **Enable** "AI-Powered Document Processing"
6. **Configure** what to extract:
   - ✅ Layout Detection (for titles, headers, sections)
   - ✅ Table Extraction (for data tables and structure)
   - Set confidence to 0.6 (recommended)
7. **Click** "Create Knowledge Base"

#### **Option B: Using Code**
```python
from framework.knowledge.knowledge_base import KnowledgeBase

# Upload some sample files first, then:
kb = KnowledgeBase(
    name="my_enhanced_docs",
    description="Documents with AI processing", 
    source_paths=[
        "uploads/presentation.pptx",
        "uploads/financial_data.xlsx", 
        "uploads/annual_report.pdf"
    ],
    enable_ml_processing=True,      # Enable AI extraction
    enable_layout_detection=True,   # Extract structure  
    enable_table_extraction=True,   # Extract tables
    ml_confidence_threshold=0.6     # Quality control
)

await KnowledgeBase.register(kb, auto_initialize=True)
```

## 🎯 Test With Sample Documents

### **Create Test Documents**

**1. Create a simple PowerPoint-like HTML file:**
```html
<!-- presentation.html -->
<h1>Q4 Business Review</h1>
<h2>Financial Performance</h2>
<table>
  <tr><th>Quarter</th><th>Revenue</th><th>Growth</th></tr>
  <tr><td>Q1</td><td>$1.2M</td><td>15%</td></tr>
  <tr><td>Q2</td><td>$1.5M</td><td>25%</td></tr>
</table>
```

**2. Create sample data file:**
```csv
# data.csv
Product,Category,Price,Stock
Widget A,Electronics,$99.99,150
Widget B,Home,$79.99,200
```

### **Process and Test**

1. **Upload both files** to a new KB with ML processing enabled
2. **Wait for processing** to complete  
3. **Test searches**:
   - *"Q2 revenue"* → Should find the $1.5M table cell
   - *"electronics pricing"* → Should find Widget A data
   - *"financial performance"* → Should find the financial section

## 📊 What You'll See

### **Enhanced Search Results**
Instead of just finding text mentions, you'll get:

- **Table-aware results**: Queries about data find actual table cells
- **Structure-aware results**: Queries about sections find relevant headers
- **Context preservation**: Related information grouped intelligently

### **Processing Logs**
```
✅ MLLayoutDetector initialized with unstructured library
🔍 Processing presentation.html with ML inference  
📊 ML processing enhanced presentation.html: 0 tables, 5 elements
✅ Knowledge base 'my_enhanced_docs' created successfully
```

### **Metadata Enhancement**  
Each processed document includes:
```json
{
  "ml_processing_applied": true,
  "ml_tables_extracted": 1,
  "ml_elements_extracted": 5, 
  "layout_elements": {
    "Title": 1,
    "Header": 1,
    "Table": 1,
    "Text": 2
  }
}
```

## 🛠️ Troubleshooting

### **"ML processing not available"**
**Fix**: Install required libraries
```bash
pip install unstructured[pdf] pdfplumber python-pptx openpyxl
```

### **"No content extracted from file"**
**Fix**: Check file format and content
- Ensure file isn't corrupted or password-protected
- Try with a simple test document first
- Check logs for specific error messages

### **"Processing failed for file"** 
**Fix**: Processing continues with standard extraction
- ML failure doesn't break KB creation
- Check if file format is supported
- Try reducing confidence threshold

### **Libraries Not Installing**
**Fix**: Try individual installation
```bash
# Install one by one to identify issues
pip install unstructured
pip install pdfplumber  
pip install python-pptx
pip install openpyxl
```

## 🎉 Next Steps

Once you have ML processing working:

### **1. Try Different Document Types**
- Upload PowerPoint presentations → See slide structure extraction
- Upload Excel files → See table and sheet processing
- Upload PDF reports → See comprehensive layout analysis

### **2. Tune Extraction Settings**  
- Adjust confidence thresholds based on your documents
- Enable/disable layout vs table extraction per use case
- Monitor search result improvements

### **3. Integration with Agents**
- Use enhanced KBs with your agents for better retrieval
- Ask agents to find specific data from tables
- Leverage structure-aware search for complex queries

### **4. Production Deployment**
- The ML processing is production-ready
- No additional infrastructure required
- Scales with your existing AgentFlow deployment

## 📚 Advanced Usage

For advanced usage, see:
- **[Complete ML Documentation](ML_DOCUMENT_PROCESSING.md)** - Full feature reference
- **[API Reference](API_ENDPOINTS.md)** - Complete API documentation  
- **[Implementation Guide](../framework/knowledge/ml/README.md)** - Technical details

You're now ready to create intelligent knowledge bases that understand document structure and provide enhanced search capabilities! 🎯
