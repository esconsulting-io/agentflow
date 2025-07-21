# Data Analysis Tools

A **lightweight** suite of tools for ad-hoc data analysis on uploaded files. These tools integrate seamlessly with existing AgentFlow infrastructure, avoiding code duplication while adding genuine new capabilities.

## 🎯 **Overview**

The data analysis tools provide **3 core new capabilities**:
- Load uploaded files into **DuckDB tables** for SQL analysis
- Execute **safe SQL queries** with performance monitoring
- Run **sandboxed Python analysis** using existing WASM security

**Integration with Existing Systems:**
- 📊 **Charts**: Integrates with existing frontend XML tags (`<BarChart>`, `<LineChart>`, etc.)
- 📁 **File Exports**: Uses existing `write_file` tool for saving results
- 🔒 **Security**: Leverages existing WASM/RestrictedPython sandboxing

## 🛠️ **Available Tools**

### 1. **`load_data`** - NEW: Data Loading into DuckDB
```python
# Load uploaded files into DuckDB tables
load_data(
    file_ids=["file-123", "file-456"], 
    table_prefix="sales"
)
# Creates: sales_1, sales_2 tables in memory
```

**NEW Capabilities:**
- Fast DuckDB native CSV loading
- JSON/XLSX parsing via pandas
- Automatic schema detection
- In-memory table creation

### 2. **`sql_query`** - Smart SQL Analysis with Token Optimization
```python
# Execute SQL queries with smart summaries to minimize token usage
sql_query("SELECT category, SUM(revenue) FROM sales_1 GROUP BY category")

# Returns compact summary + file UUID instead of full data:
{
    "status": "success",
    "summary": {
        "row_count": 150,
        "columns": ["category", "revenue"],
        "sample_data": [
            {"category": "Electronics", "revenue": 50000},
            {"category": "Clothing", "revenue": 30000},
            {"category": "Books", "revenue": 15000}
        ],
        "numeric_stats": {
            "revenue": {"min": 15000, "max": 50000, "mean": 31667}
        }
    },
    "file_uuid": "550e8400-e29b-41d4-a716-446655440000",
    "message": "Query executed successfully. 150 rows saved to file. Use read_file('550e8400-e29b-41d4-a716-446655440000') for full results if needed."
}

# Agent gets summary (saves ~90% tokens), can fetch full data if needed:
read_file("550e8400-e29b-41d4-a716-446655440000")
```

**Token-Optimized Features:**
- **Smart summaries** instead of full results (massive token savings)
- **File UUID system** for accessing complete data when needed
- **Agent flexibility** - summary for quick answers, full data for deep analysis
- **UI displays complete results** regardless of what agent receives

### 3. **`python_analysis`** - Secure Python Execution  
```python
# Run Python analysis in existing WASM sandbox
python_analysis(
    code="""
    result = df.describe()
    correlation = df.corr()
    print(f"Dataset shape: {df.shape}")
    """,
    table_name="sales_1"
)
```

**Leverages Existing Security:**
- Uses existing `SecureExecutor` WASM sandboxing
- RestrictedPython fallback
- Automatic DataFrame loading from DuckDB

### 4. **`list_tables`** - Schema Inspection
```python
# Explore loaded data structures
list_tables()
# Returns schema info for all DuckDB tables
```

## 🔄 **Complete Workflow Example**

```python
# 1. Load uploaded CSV file
load_data(file_ids=["uploaded-sales-file"], table_prefix="sales")

# 2. Explore the data structure  
schema = list_tables()

# 3. Run SQL analysis - GETS SUMMARY + UUID (saves massive tokens!)
analysis = sql_query("SELECT product_category, AVG(price) as avg_price FROM sales_1 GROUP BY product_category")

# Agent receives compact summary instead of 1000 rows:
{
    "summary": {
        "row_count": 1000,
        "columns": ["product_category", "avg_price"], 
        "sample_data": [{"product_category": "Electronics", "avg_price": 299.99}]
    },
    "file_uuid": "550e8400-e29b-41d4-a716-446655440000"
}

# 4. Agent can answer user's question with just the summary!
# "Your electronics category averages $299.99, with 1000 products analyzed."

# 5. If agent needs more details, it can fetch full data:
full_data = read_file("550e8400-e29b-41d4-a716-446655440000")

# 6. Frontend UI automatically shows complete table regardless
# 7. Export results using existing write_file tool
write_file(
    path="analysis_results.csv", 
    operation="write",
    content=analysis_results
)
```

## 💡 **Token Optimization Benefits**

### **Before (Wasteful):**
```python
sql_query("SELECT * FROM large_table")
# Agent receives: 50,000 tokens of raw data
# Agent uses: 200 tokens to answer "How many customers?"
# Efficiency: 0.4% 😱
```

### **After (Smart):**
```python
sql_query("SELECT * FROM large_table") 
# Agent receives: 500 tokens (summary)
# Agent uses: 200 tokens to answer "How many customers?"  
# Efficiency: 40% 🎉
# Token savings: 99%!
```

### **When Agent Needs Full Data:**
```python
# Agent gets summary, realizes it needs more detail
read_file("uuid-123")
# Now gets full data only when necessary
# Still saves 90%+ tokens in most cases
```

## 🤖 **System Prompt Integration**

**Add this to your agent system prompts:**

```
DATA ANALYSIS WORKFLOW:

When working with data analysis tools:

1. SQL queries return SUMMARIES + file UUIDs to save tokens
2. Use the summary to answer user questions when possible  
3. Only call read_file(uuid) if you need the complete dataset
4. The UI will show full results to users regardless

File UUID Pattern:
- SQL queries save results and return UUID like "550e8400-e29b-41d4-a716-446655440000"
- To get full data: read_file("550e8400-e29b-41d4-a716-446655440000")
- UUIDs are automatically recognized by read_file tool

Example efficient workflow:
1. sql_query() -> get summary + UUID
2. Answer user with summary info  
3. If more detail needed -> read_file(uuid)
```

## 🎨 **Frontend Chart Integration**

**Instead of** generating backend charts, we intelligently suggest frontend XML tags:

```python
# SQL query returns:
{
    "results": "...data...",
    "chart_xml": "<BarChart x='Q1,Q2,Q3,Q4' y='100,150,130,180' title='Quarterly Revenue' />"
}

# Frontend renders sophisticated ApexCharts automatically:
# - Interactive tooltips and animations
# - Responsive design and theming  
# - Download/zoom capabilities
# - Consistent with existing UI design system
```

**Supported Chart Types:**
- `<BarChart>` - Categorical data analysis
- `<LineChart>` - Time series and trends
- `<DonutChart>` - Distribution analysis  
- `<Sparkline>` - Inline micro-charts

## 🔄 **Tool Consolidation**

**Removed Duplicates:**
- ❌ `export_results` → Use existing `write_file` tool
- ❌ `create_visualization` → Use existing frontend XML chart tags  
- ❌ `create_dashboard` → Frontend supports multiple charts naturally

**Why This is Better:**
- 🎯 **No Code Bloat**: Leverages existing proven systems
- 🎨 **Better UX**: Frontend charts are interactive and responsive
- 🔧 **Easier Maintenance**: One charting system instead of two
- ⚡ **Better Performance**: Client-side rendering vs server-side image generation

## 🏗️ **Architecture**

### **Minimalist Design**
- **3 Core Tools** that add genuine new value
- **Integrates** with existing file operations, security, and frontend
- **No New Dependencies** for visualization (uses existing ApexCharts)
- **Leverages** existing WASM sandbox and file attachment systems

### **Data Flow**
```
📁 File Upload (existing) 
    ↓
🔄 load_data (NEW: DuckDB tables)
    ↓  
📊 sql_query (NEW: Analysis + Chart XML)
    ↓
🎨 Frontend XML Tags (existing: Rich charts)
    ↓
💾 write_file (existing: Save results)
```

## 🔐 **Security Features**

### **SQL Safety** (NEW)
- Only SELECT statements allowed
- Query timeouts and row limits
- No DDL/DML operations

### **Python Safety** (Existing)
- WASM sandboxing for isolation
- RestrictedPython fallback
- Execution timeouts

### **Data Privacy** (Existing)
- In-memory processing only
- Automatic cleanup
- Audit logging

## 🚀 **Performance Optimizations**

- **DuckDB**: Lightning-fast analytical queries
- **In-Memory**: No disk I/O for table operations
- **Row Limits**: 10K max results for UI responsiveness
- **Query Timeouts**: 30 seconds max execution
- **Frontend Rendering**: Client-side charts reduce server load

## 🔧 **Dependencies Added**

**Minimal New Dependencies:**
```txt
duckdb>=0.10.0          # Fast analytical database
# Visualization deps REMOVED - using existing frontend
# Export deps REMOVED - using existing write_file
```

**Total Impact:** Only 1 new dependency for core functionality!

## 🧪 **Testing**

```bash
# Test the 3 core tools
python -m pytest tests/tools/test_data_core.py -v

# Integration test with existing systems  
python -m pytest tests/integration/test_data_integration.py -v
```

## 🤝 **Integration Benefits**

### **With Existing Tools**
- File uploads → `load_data` → SQL analysis
- SQL results → `write_file` for CSV export
- Python analysis → uses existing sandboxing

### **With Frontend**
- SQL → Chart XML → ApexCharts rendering
- Consistent theming and interactions
- No new frontend dependencies

### **Clean Architecture**
- No overlapping functionality
- Leverages proven existing systems
- Minimal new code surface area

---

This implementation follows your preference for **clean, tight codebases** by removing bloat and integrating with existing systems rather than duplicating functionality. 