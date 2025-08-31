# Sample ML Documents for Testing

This directory contains sample documents in various formats for testing ML document processing capabilities.

## Files Included

### `sample_presentation.html`
**Format**: HTML (simulates PowerPoint structure)  
**Content**: Business review presentation with:
- 4 slides with titles and content
- 2 embedded tables (financial performance, customer metrics)
- Bullet points and structured content
- Headers and sections

**ML Processing Tests**: Layout detection, table extraction

### `sample_data.csv` 
**Format**: CSV (Excel-compatible)
**Content**: Product catalog data with:
- 10 products across multiple categories
- Structured columns: ID, Name, Category, Price, Stock, etc.
- Mixed data types: text, numbers, dates, ratings

**ML Processing Tests**: Table extraction, data structure analysis

### Usage in Tests

These files are used by:
- `agentflow/tests/integration/test_ml_document_processing.py` 
- End-to-end integration tests
- ML processor validation
- Knowledge base creation testing

The files simulate real-world documents while being simple enough for automated testing.

## Expected ML Extraction Results

### From `sample_presentation.html`:
- **Layout Elements**: 4 slide titles, multiple headers, bullet points
- **Tables**: 2 tables (financial performance + customer metrics)
- **Structure**: Clear document flow and hierarchy

### From `sample_data.csv`:
- **Table Structure**: Headers + 10 data rows
- **Data Types**: Product info, pricing, inventory data
- **Relationships**: Category grouping, supplier information

## Adding New Test Documents

To add new test documents:

1. **Create the file** in this directory
2. **Add to test fixtures** in integration tests  
3. **Update this README** with file description
4. **Verify ML processing** works with the new format

Focus on realistic document structures that users commonly upload to knowledge bases.
