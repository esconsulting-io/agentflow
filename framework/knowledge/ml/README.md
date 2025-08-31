# Lightweight ML Document Processing

This module provides lightweight document element extraction without heavy ML model dependencies. It uses proven open-source libraries to extract tables, headers, sections, and other document elements.

## Libraries Used

### 🚀 **Primary: unstructured** 
- **Purpose**: General document element extraction
- **Extracts**: Text, Title, Figure, Table, Header, Footer, References, Equations
- **Strategy**: Uses "fast" strategy to avoid downloading large ML models
- **Formats**: PDF, DOCX, HTML, TXT, and more

### 📊 **Enhanced Tables: pdfplumber**
- **Purpose**: Enhanced table extraction from PDFs
- **Strengths**: Superior table structure recognition
- **Formats**: PDF only
- **Use**: Primary table extraction method for PDFs

## Installation

Add these dependencies to your requirements.txt:

```txt
unstructured>=0.10.0
unstructured[pdf]>=0.10.0  
pdfplumber>=0.9.0
```

Install with:
```bash
pip install unstructured[pdf] pdfplumber
```

## Usage

### Layout Detection

```python
from framework.knowledge.ml.layout_recognizer import MLLayoutDetector

# Initialize detector
detector = MLLayoutDetector()

# Check if available
if detector.is_available():
    print("✅ Layout detection ready!")
    
    # Process files
    results = await detector.detect_layout_ml([
        "document.pdf",
        "report.docx"
    ])
    
    for file_idx, elements in enumerate(results):
        print(f"\nFile {file_idx} extracted {len(elements)} elements:")
        for element in elements:
            print(f"  - {element['type']}: {element['text'][:100]}...")
```

### Table Extraction

```python
from framework.knowledge.ml.table_recognizer import MLTableExtractor

# Initialize extractor  
extractor = MLTableExtractor()

if extractor.is_available():
    print("✅ Table extraction ready!")
    
    # Extract tables
    results = await extractor.extract_tables_ml([
        "data_report.pdf",
        "spreadsheet.xlsx"
    ])
    
    for file_idx, tables in enumerate(results):
        print(f"\nFile {file_idx} extracted {len(tables)} tables:")
        for table in tables:
            print(f"  - Table {table['table_index']}: {table['shape']} shape")
            print(f"    Headers: {table['headers']}")
            print(f"    Data rows: {len(table['data'])}")
```

### Model Manager

```python
from framework.knowledge.ml.model_manager import ModelManager

manager = ModelManager()
info = manager.get_model_info()

print("ML Capabilities:")
print(f"  unstructured: {info['lightweight_libraries']['unstructured']}")
print(f"  pdfplumber: {info['lightweight_libraries']['pdfplumber']}")
print(f"  Available: {manager.is_available()}")
```

## Element Types Extracted

### Layout Elements
- **Text**: Regular paragraph text
- **Title**: Document titles and headings  
- **Figure**: Images and diagrams
- **Figure caption**: Image captions
- **Table**: Data tables
- **Table caption**: Table captions
- **Header**: Page headers
- **Footer**: Page footers  
- **Reference**: Bibliography entries
- **Equation**: Mathematical formulas

### Table Structure
- **Headers**: Column names
- **Data**: Table rows as list of lists
- **DataFrame**: Pandas-compatible dict format
- **Shape**: [rows, columns] dimensions
- **Metadata**: Page numbers, extraction method, confidence

## Integration with Hybrid Processor

The system automatically uses these lightweight implementations through the `HybridVisionProcessor`:

```python
from framework.knowledge.processors.vision.hybrid_vision_processor import HybridVisionProcessor

processor = HybridVisionProcessor()
# Automatically detects and uses unstructured/pdfplumber if available
# Falls back to rule-based processing if not available
```

## Performance & Resource Usage

### ✅ **Lightweight Benefits**
- **No model downloads**: Works immediately after pip install
- **Low memory usage**: No GPU or heavy tensor operations required  
- **Fast startup**: No model loading time
- **Cross-platform**: Works on CPU-only environments
- **Production ready**: Stable, well-maintained libraries

### 🎯 **Accuracy**
- **Tables**: Very high accuracy with pdfplumber
- **Layout**: Good accuracy for common document types
- **Text extraction**: Excellent for structured documents
- **Confidence**: Based on extraction success, not ML confidence scores

## Error Handling

The system gracefully handles missing dependencies:

```python
# If unstructured is not installed:
# ⚠️ unstructured library not available: No module named 'unstructured'

# If no libraries available:  
# ⚠️ No table extraction libraries available

# Always falls back to rule-based processing in HybridVisionProcessor
```

## Future Enhancements

While this implementation focuses on lightweight extraction, the architecture supports future enhancements:

- **API Integration**: Add support for cloud services (AWS Textract, Google Document AI)
- **Model Caching**: Cache ONNX models for heavy processing when needed
- **Specialized Extractors**: Domain-specific table/form extraction
- **Quality Scoring**: Enhanced confidence metrics

## Comparison with RAGFlow

This implementation provides similar functionality to RAGFlow's ML pipeline but with different trade-offs:

| Feature | RAGFlow | Our Implementation |
|---------|---------|-------------------|
| Setup Complexity | High (ONNX models) | Low (pip install) |
| Resource Usage | High (GPU preferred) | Low (CPU only) |
| Accuracy | Very High | High |
| Table Extraction | TSR models | pdfplumber + unstructured |
| Layout Detection | YOLO models | unstructured fast strategy |
| Startup Time | Slow (model loading) | Fast (immediate) |

Both approaches are valid - this implementation prioritizes "just works" simplicity while maintaining good extraction quality.
