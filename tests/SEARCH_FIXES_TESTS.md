# Search Fixes Validation Tests

This test suite validates the 4 major search architecture fixes implemented to address critical issues in the knowledge base and retrieval system.

## 🎯 What We're Testing

### 1. **Search Type Validation Fix**
- **Problem**: Keyword searches internally used hybrid mode, making the API misleading
- **Fix**: Direct mapping of search types to their actual implementations
- **Test**: Validates that `search_type="keyword"` uses pure keyword/BM25 search, not hybrid

### 2. **Reciprocal Rank Fusion (RRF) Implementation** 
- **Problem**: Simple deduplication instead of proper result fusion
- **Fix**: Implemented robust RRF algorithm for merging results from multiple queries
- **Test**: Validates RRF scoring formula: `1/(k + rank)` and proper deduplication

### 3. **BM25 Incremental Updates**
- **Problem**: O(n²) complexity due to rebuilding entire BM25 index on each addition
- **Fix**: Incremental corpus updates with efficient rebuild strategy
- **Test**: Validates performance and correctness of incremental document addition

### 4. **ChromaDB Integration Improvements**
- **Problem**: Ignored pre-computed embeddings, no hybrid search, limited metadata filtering
- **Fix**: Uses pre-computed embeddings, adds BM25 for hybrid search, enhanced filtering
- **Test**: Validates all search types work and embeddings are used efficiently

## 🚀 How to Run Tests

### Quick Test (Recommended)
```bash
# From the agentflow directory
python tests/run_search_fixes_tests.py
```

### Verbose Output
```bash
python tests/run_search_fixes_tests.py --verbose
```

### Run Specific Test
```bash
python tests/run_search_fixes_tests.py --test "test_rrf_implementation"
```

### Using pytest Directly
```bash
# Run all search fixes tests
pytest tests/core/test_search_fixes.py -v

# Run specific test
pytest tests/core/test_search_fixes.py::TestSearchFixes::test_search_type_validation_fix -v
```

## 📋 Test Coverage

The test suite includes:

| Test Function | What It Validates |
|---------------|-------------------|
| `test_search_type_validation_fix` | Search types map correctly (semantic/keyword/hybrid) |
| `test_rrf_implementation` | RRF algorithm works correctly with proper scoring |
| `test_bm25_incremental_updates` | BM25 updates incrementally without O(n²) rebuilds |
| `test_chromadb_integration_fixes` | ChromaDB supports all features with pre-computed embeddings |
| `test_search_type_consistency` | FAISS and ChromaDB behave consistently |
| `test_metadata_filtering_enhancement` | Enhanced metadata filtering works correctly |
| `test_performance_improvements` | Fixes don't degrade performance |

## 🔧 Test Setup

The tests use:
- **Temporary directories** for isolated testing
- **Sample documents** with varied content types (technical, documentation, process)
- **Both FAISS and ChromaDB** backends for comprehensive validation
- **SentenceTransformer embeddings** for consistent results

## 📊 Expected Results

When all tests pass, you should see:

```
🎉 All search fixes tests passed!

Summary of validated fixes:
✅ Search types now map correctly to implementations
✅ RRF properly fuses results from multiple queries
✅ BM25 updates incrementally (O(n) instead of O(n²))
✅ ChromaDB supports all search types and uses pre-computed embeddings
```

## 🐛 Troubleshooting

### Common Issues

1. **Import Errors**
   - Ensure you're running from the `agentflow` directory
   - Check that all dependencies are installed

2. **Missing pytest**
   ```bash
   pip install pytest pytest-asyncio
   ```

3. **ChromaDB Issues**
   ```bash
   pip install chromadb
   ```

4. **SentenceTransformers Issues**
   ```bash
   pip install sentence-transformers
   ```

### Test Failures

If tests fail:

1. Check the detailed output for specific error messages
2. Ensure the fixes were properly applied to the source files
3. Verify no conflicting changes were made to the knowledge base system
4. Run tests individually to isolate issues:
   ```bash
   pytest tests/core/test_search_fixes.py::TestSearchFixes::test_search_type_validation_fix -v -s
   ```

## 📈 Performance Expectations

The tests validate that our fixes:
- **Don't degrade search performance** 
- **Improve BM25 update performance** (incremental vs full rebuild)
- **Maintain result quality** while fixing architectural issues
- **Work consistently across both FAISS and ChromaDB**

## 🔄 Integration with CI/CD

To integrate with your CI/CD pipeline, add:

```yaml
- name: Test Search Fixes
  run: |
    cd agentflow
    python tests/run_search_fixes_tests.py
```

Or use pytest directly:

```yaml
- name: Test Search Architecture
  run: pytest agentflow/tests/core/test_search_fixes.py -v
```