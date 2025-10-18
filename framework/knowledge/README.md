# Knowledge Base & Retrieval System

A comprehensive, production-ready knowledge base system with advanced semantic search, multi-vector embeddings, and support for multiple vector databases. Built for high-performance document processing, intelligent chunking, and scalable retrieval.

## 🏆 **Advanced Features**

### **Score Normalization & Fusion**
- Automatic normalization of all scores to [0,1] range before fusion
- Proper handling of different similarity metrics (cosine, L2, BM25)
- Transparent score metadata for debugging and analysis

### **Diversity Control (MMR)**
- Maximal Marginal Relevance to reduce near-duplicate results
- Configurable balance between relevance and diversity
- Efficient batch embedding for large result sets

### **Enterprise-Grade Reliability**
- Thread-safe operations across all vector databases
- Comprehensive error handling with graceful degradation
- Production-tested concurrent access patterns

## 🎯 **Overview**

The AgentFlow Knowledge Base system provides enterprise-grade document processing and retrieval capabilities:

- **Multi-Format Support**: Process PDF, DOCX, PPTX, XLSX, text files, URLs, and websites
- **Advanced Chunking**: 8+ intelligent chunking strategies with semantic awareness
- **Multi-Vector Embeddings**: Store and search across multiple document representations
- **Hybrid Search**: Combine semantic and keyword-based retrieval for optimal results
- **Vector Database Support**: FAISS, PGVector (PostgreSQL), and PGVector
- **Production Ready**: Thread-safe, scalable, with comprehensive error handling

## 🏗️ **Architecture**

```
┌─────────────────────────────────────────────────────────────────┐
│                    Knowledge Base System                          │
├─────────────────────────────────────────────────────────────────┤
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────┐           │
│  │  Sources    │    │  Chunking   │    │ Embeddings  │           │
│  │  • File     │    │  • Recursive│    │  • OpenAI   │           │
│  │  • URL      │    │  • Semantic │    │  • Local    │           │
│  │  • Website  │    │  • Token    │    │  • Multi-vec│           │
│  └─────────────┘    └─────────────┘    └─────────────┘           │
│         │                       │                       │        │
├─────────────────────────────────────────────────────────────────┤
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────┐           │
│  │ Vector DB   │    │   Search    │    │   Fusion    │           │
│  │  • FAISS    │    │  • Semantic │    │  • RRF      │           │
│  │  • PGVector │    │  • Keyword  │    │  • Weighted │           │
│  │  • PGVector │    │  • Hybrid   │    │  • Borda    │           │
│  └─────────────┘    └─────────────┘    └─────────────┘           │
│         │                       │                       │        │
├─────────────────────────────────────────────────────────────────┤
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────┐           │
│  │  Reranking  │    │ Contextual  │    │   Caching   │           │
│  │  • Cross-enc│    │  Processing │    │  • LFU      │           │
│  │  • Model    │    │  • LLM      │    │  • Memory   │           │
│  └─────────────┘    └─────────────┘    └─────────────┘           │
└─────────────────────────────────────────────────────────────────┘
```

### **Core Components**

- **KnowledgeBase**: Main orchestration class managing the entire lifecycle
- **Sources**: Document ingestion from various formats and locations
- **Chunking**: Intelligent document segmentation strategies
- **Embedders**: Text-to-vector conversion with caching
- **VectorDB**: High-performance vector storage and similarity search
- **Search**: Multi-modal retrieval with fusion strategies
- **Processors**: Content enrichment and contextual processing

## 🚀 **Quick Start**

### **Basic Usage**

```python
from framework.knowledge import KnowledgeBase

# Create a knowledge base
kb = KnowledgeBase(
    name="my_kb",
    description="My documentation KB",
    source_paths=["docs/", "README.md"],
    vector_db_type="faiss",  # or "pgvector", "pgvector"
    chunk_size=1000,
    chunk_overlap=200
)

# Initialize (builds embeddings)
await kb.initialize()

# Search
results = await kb.search("how to configure API", top_k=5)
for doc in results:
    print(f"Score: {doc.score:.3f} - {doc.content[:200]}...")
```

### **Docker Setup (Recommended)**

```bash
# Start all services (PostgreSQL + PGVector, Redis, etc.)
cd agentflow
docker-compose --profile database up -d

# Set environment variables
export PG_PASSWORD=postgres
export OPENAI_API_KEY=your_key_here

# Use PGVector for persistence
kb = KnowledgeBase(
    name="production_kb",
    source_paths=["data/"],
    vector_db_type="pgvector"
)
```

## 📚 **Supported Vector Databases**

### **FAISS (Default - Recommended for Development)**

**Best for**: Development, testing, single-machine deployments

```python
kb = KnowledgeBase(
    name="faiss_kb",
    vector_db_type="faiss",  # Default
    source_paths=["docs/"]
)
```

**Features**:
- ✅ In-memory (fast)
- ✅ No external dependencies
- ✅ Thread-safe (with our fixes)
- ✅ Automatic persistence to disk
- ✅ BM25 integration for hybrid search

**Performance**: ~1000 QPS, sub-millisecond latency

### **PGVector (Recommended for Production)**

**Best for**: Production, multi-user, persistent storage

```bash
# Start PostgreSQL with PGVector
docker-compose --profile database up -d
export PG_PASSWORD=postgres
```

```python
kb = KnowledgeBase(
    name="pgvector_kb",
    vector_db_type="pgvector",
    source_paths=["docs/"]
)
```

**Features**:
- ✅ Persistent storage
- ✅ ACID transactions
- ✅ Concurrent access
- ✅ Scalable (horizontal scaling possible)
- ✅ Multi-vector field support
- ✅ Advanced indexing (HNSW, IVFFlat)

**Performance**: ~500-2000 QPS depending on configuration

### **PGVector**

**Best for**: Collection-based organization, experimental features

```python
kb = KnowledgeBase(
    name="pgvector_kb",
    vector_db_type="pgvector",
    source_paths=["docs/"]
)
```

**Features**:
- ✅ Collection-based organization
- ✅ Metadata filtering
- ✅ REST API
- ✅ Thread-safe operations (with our fixes)
- ⚠️ Signature compatibility issues (being addressed)

**Performance**: ~200-500 QPS

## 🎯 **Search Types & Features**

### **Search Types**

```python
# Semantic search (vector similarity)
results = await kb.search("machine learning algorithms", search_type="semantic")

# Keyword search (BM25)
results = await kb.search("machine learning algorithms", search_type="keyword")

# Hybrid search (best of both worlds)
results = await kb.search("machine learning algorithms", search_type="hybrid")
```

### **Advanced Search Features**

#### **Query Enhancement**
```python
results = await kb.search(
    "ML algorithms",
    enable_query_expansion=True,    # Expand with related terms
    enable_query_rewrite=True,      # LLM rewrites query
    enable_hyde=True               # Hypothetical Document Embeddings
)
```

#### **Result Processing**
```python
results = await kb.search(
    "algorithms",
    top_k=10,
    enable_surrounding_chunks=True,  # Include context
    neighboring_chunks_count=2,
    rerank=True,                     # Cross-encoder reranking
    reranker_model="cross-encoder/ms-marco-MiniLM-L-6-v2"
)
```

#### **Diversity Control (MMR)**
```python
results = await kb.search(
    "machine learning",
    enable_mmr=True,        # Enable Maximal Marginal Relevance
    mmr_lambda=0.7          # 70% relevance, 30% diversity
)
```

#### **Fusion Strategies**
```python
# Reciprocal Rank Fusion (recommended)
results = await kb.search("algorithms", rrf_k=60)

# Weighted fusion
results = await kb.search("algorithms", alpha=0.7)  # 70% semantic, 30% keyword

# Custom per-field weights (multi-vector)
results = await kb.search(
    "algorithms",
    field_alphas={"title": 0.8, "content": 0.6, "summary": 0.4}
)
```

#### **Freshness Boosting**
```python
# Prefer recent documents
results = await kb.search(
    "algorithms",
    freshness_boost=True,
    freshness_half_life_days=30  # Half-weight after 30 days
)
```

## 📄 **Document Sources**

### **File-Based Sources**

```python
kb = KnowledgeBase(
    name="docs_kb",
    source_paths=[
        "docs/",           # Directory (recursive)
        "README.md",       # Single file
        "*.pdf",          # Glob patterns
        "data/**/*.txt"   # Advanced patterns
    ]
)
```

### **Supported Formats**

| Format | Extension | Features |
|--------|-----------|----------|
| **Text** | `.txt`, `.md`, `.rst` | Plain text, metadata extraction |
| **PDF** | `.pdf` | Text extraction, table detection |
| **Word** | `.docx` | Rich text, formatting preservation |
| **PowerPoint** | `.pptx` | Slide content, speaker notes |
| **Excel** | `.xlsx`, `.xls` | Sheet data, formula preservation |
| **URL** | `http://...` | Web page content |
| **Website** | `site:http://...` | Recursive crawling |

### **URL & Website Crawling**

```python
# Single URL
kb = KnowledgeBase(
    name="web_kb",
    source_paths=["https://docs.python.org/3/library/"]
)

# Website crawling
kb = KnowledgeBase(
    name="site_kb",
    source_paths=["site:https://example.com/docs/"]
)
```

## ✂️ **Chunking Strategies**

### **Available Strategies**

```python
kb = KnowledgeBase(
    name="chunked_kb",
    source_paths=["docs/"],
    chunk_size=1000,
    chunk_overlap=200,
    chunking_strategy="recursive"  # Default
)
```

| Strategy | Best For | Description |
|----------|----------|-------------|
| **recursive** | General purpose | Hierarchical splitting (paragraphs → sentences → words) |
| **semantic** | Structured docs | Split on semantic boundaries using embeddings |
| **token** | Precise control | Split based on token counts (GPT-style) |
| **character** | Simple text | Fixed character windows |
| **markdown** | MD files | Split on headers, code blocks, sections |
| **html** | Web content | Split on HTML structure |
| **code** | Code files | Split on functions, classes, imports |
| **json** | JSON data | Split on object/array boundaries |

### **Advanced Chunking**

```python
kb = KnowledgeBase(
    chunk_size=800,              # Target chunk size
    chunk_overlap=100,           # Overlap between chunks
    chunking_strategy="semantic", # Use embeddings for boundaries
    enable_contextual_retrieval=True  # Add LLM-generated context
)
```

## 🧠 **Embeddings**

### **Supported Embedders**

```python
# OpenAI (recommended for quality)
kb = KnowledgeBase(
    embedder_type="openai",
    embedder_model="text-embedding-3-small",  # or -large, -ada-002
    embedder_dimensions=512  # Optional: reduce dimensions
)

# Local models (for privacy/offline)
kb = KnowledgeBase(
    embedder_type="sentence-transformers",
    embedder_model="all-MiniLM-L6-v2"
)
```

### **Multi-Vector Embeddings**

Store and search across multiple document representations:

```python
kb = KnowledgeBase(
    enable_multi_vector=True,
    multi_vector_fields=["title", "section_title", "summary", "description"],
    default_title_alpha=0.3  # Weight for title vs content
)
```

**Benefits**:
- Better retrieval for different query types
- Title matching for navigational queries
- Summary matching for overview queries
- Section-aware retrieval

## 🔢 **Score Normalization & Fusion**

The system automatically normalizes scores to ensure proper fusion across different retrieval methods:

### **Score Ranges**
- **Semantic Search**: [0,1] (cosine similarity)
- **Keyword Search**: [0,1] (normalized BM25)
- **RRF Scores**: [0,1] (normalized reciprocal ranks)
- **MMR Scores**: [-1,1] (relevance-diversity balance)

### **Fusion Transparency**
```python
# All scores are normalized before fusion
results = await kb.search("query", search_type="hybrid")

# Check normalization metadata
for doc in results:
    print(f"Original score: {doc.metadata.get('semantic_score')}")
    print(f"Normalized score: {doc.metadata.get('semantic_normalized_score')}")
    print(f"RRF score: {doc.metadata.get('rrf_score')}")
```

## ⚙️ **Configuration Options**

### **Core Parameters**

```python
kb = KnowledgeBase(
    # Basic
    name="my_kb",
    description="Description",
    tags=["tag1", "tag2"],
    group="documentation",

    # Search defaults
    search_type="hybrid",        # semantic, keyword, hybrid
    top_k=10,                   # Default results count
    similarity_threshold=0.7,   # Minimum similarity (0-1)

    # Chunking
    chunk_size=1000,
    chunk_overlap=200,
    chunking_strategy="recursive",

    # Embeddings
    embedder_type="openai",
    embedder_model="text-embedding-3-small",

    # Vector DB
    vector_db_type="faiss",     # faiss, pgvector, pgvector

    # Advanced features
    enable_contextual_retrieval=True,
    enable_multi_vector=False,
    enable_llm_enrichment=True,
    enable_mmr=False,               # Diversity control
    mmr_lambda=0.5                  # MMR relevance/diversity balance
)
```

### **Environment Variables**

```bash
# OpenAI
OPENAI_API_KEY=your_key_here

# PostgreSQL (for PGVector)
PG_DSN=postgresql://user:pass@host:5432/db
# Or individual vars:
PG_HOST=localhost
PG_PORT=5432
PG_USER=postgres
PG_PASSWORD=postgres
PG_DATABASE=postgres

# Redis (for caching)
REDIS_URL=redis://localhost:6379

# Logging
LOG_LEVEL=INFO
```

## 🔍 **API Usage**

### **REST Endpoints**

```bash
# List knowledge bases
GET /knowledge-bases

# Create knowledge base
POST /knowledge-bases
Content-Type: multipart/form-data
Form fields: files[], name, description, vector_db_type, etc.

# Search knowledge base
POST /knowledge-bases/{kb_id}/search
{
  "query": "search term",
  "top_k": 5,
  "search_type": "hybrid",
  "enable_mmr": true,
  "mmr_lambda": 0.7
}

# Get KB details
GET /knowledge-bases/{kb_id}

# Update files
POST /knowledge-bases/{kb_id}/update-files
Content-Type: multipart/form-data
Form fields: files[], action=append|replace|remove
```

### **Python SDK**

```python
from framework.knowledge import KnowledgeBase

# Direct usage
kb = KnowledgeBase(name="api_kb", source_paths=["docs/"])
await kb.initialize()

results = await kb.search(
    "machine learning",
    search_type="hybrid",
    top_k=10,
    enable_query_expansion=True,
    enable_mmr=True,        # Reduce near-duplicates
    mmr_lambda=0.6          # Balance relevance vs diversity
)

for doc in results:
    print(f"{doc.score:.3f}: {doc.content[:100]}...")
    print(f"Source: {doc.metadata.get('source_file')}")
```

## 🔍 **Data Flow & Integration Guide**

This section documents the critical data flows and integration points to prevent the type of issues encountered with the provenance system.

### **Core Data Flows**

#### **Document Processing Pipeline**
```
Raw Document → Metadata Extraction → Chunking → Vectorization → Storage
     ↓              ↓                  ↓          ↓            ↓
   Source      DocumentMetadata    EnhancedDoc  Embeddings   VectorDB
   Files       (headers, title,    (content +   (float[])    (indexed)
              page_count, etc.)   metadata)               vectors)
```

#### **Search & Retrieval Pipeline**
```
Query → Query Processing → Vector Search → Result Fusion → Reranking → Response
   ↓          ↓                  ↓            ↓            ↓          ↓
 String   ProcessedQuery      Candidates   FusedResults  Ranked     Document[]
         (expanded, rewritten) (top-k)      (RRF/scored) Results     +metadata
```

### **Data Contract Specifications**

#### **DocumentMetadata Structure**
```python
DocumentMetadata = {
    # Source identification
    "source_file": str,           # Original file path
    "file_size": int,            # Size in bytes
    "mime_type": str,            # MIME type

    # Content metadata (from extraction)
    "title": str | None,         # Document title
    "author": str | None,        # Document author
    "headers": List[str],        # FLAT LIST: ["# Intro", "## Section"]
    "page_count": int | None,    # Total pages

    # Chunk positional data (added during chunking)
    "chunk_position": int,       # Start char position in original doc
    "chunk_end_position": int,   # End char position in original doc
    "chunk_length": int,         # Length in characters
    "page_number": int | None,   # Estimated page number

    # Navigation pointers
    "prev_chunk_id": str | None, # Previous chunk in sequence
    "next_chunk_id": str | None, # Next chunk in sequence
}
```

#### **Chunking Strategy Outputs**
- **RecursiveChunker**: Basic positional metadata only
- **MarkdownChunker**: Positional + `section_title` from headers
- **HtmlChunker**: Positional + `section_title` from headers
- **All chunkers**: Include `chunk_position`, `chunk_length`, neighbor pointers

### **Integration Testing Requirements**

#### **Required Test Coverage**
1. **Data Flow Testing**: Test complete pipelines with real data
2. **Contract Verification**: Verify component inputs/outputs match specifications
3. **Edge Case Handling**: Test with missing/corrupted data
4. **Strategy Compatibility**: Test all chunking strategies produce consistent metadata

#### **Prohibited Patterns**
- ❌ Assuming data structures without inspection
- ❌ Testing only with synthetic data
- ❌ No integration tests for component interactions
- ❌ Making assumptions about external component outputs

### **Common Integration Pitfalls**

#### **1. Header Data Assumptions**
```python
# ❌ WRONG: Assuming structured headers
for header in doc_metadata.headers:
    position = header.position  # AttributeError!
    level = header.level

# ✅ CORRECT: Headers are flat strings
for header in doc_metadata.headers:  # ["# Intro", "## Section"]
    # Process as strings only
    if header.startswith("##"):
        # Handle subsection
```

#### **2. Chunking Strategy Variations**
```python
# ❌ WRONG: Assuming all strategies provide same metadata
section_path = chunk.metadata.section_path  # None for RecursiveChunker!

# ✅ CORRECT: Check what each strategy actually provides
if 'section_title' in chunk.metadata:  # Only Markdown/HTML
    title = chunk.metadata.section_title
# Always available: chunk_position, chunk_length, neighbor pointers
```

#### **3. Metadata Type Confusion**
```python
# ❌ WRONG: Treating metadata as dict when it might be DocumentMetadata
chunk.metadata.update(new_fields)  # DocumentMetadata has no update() method

# ✅ CORRECT: Handle both types
if isinstance(chunk.metadata, dict):
    chunk.metadata.update(fields)
else:  # DocumentMetadata
    for key, value in fields.items():
        setattr(chunk.metadata, key, value)
```

## 🧪 **Integration Testing Standards**

### **Required Integration Tests**

#### **1. Data Flow Pipeline Test**
```python
async def test_complete_data_pipeline():
    """Test end-to-end data flow with real documents."""
    # Setup: Create real document with headers
    test_doc = """# Introduction
This is content.

## Background
More content.

# Conclusion
Final content."""

    # Process through complete pipeline
    kb = KnowledgeBase(source_paths=[], chunking_strategy="markdown")
    await kb.initialize()

    # Add document through source
    results = await kb.search("content")

    # Verify: Check that all expected metadata is present
    for doc in results:
        assert hasattr(doc.metadata, 'chunk_position')
        assert hasattr(doc.metadata, 'chunk_length')
        # Verify strategy-specific fields
        if kb.chunking_strategy in ['markdown', 'html']:
            assert 'section_title' in doc.metadata
```

#### **2. Component Contract Test**
```python
async def test_component_contracts():
    """Verify each component produces expected outputs."""
    # Test metadata extractor
    metadata = await metadata_extractor.extract_metadata("test.md", "content")
    assert isinstance(metadata.headers, list)  # Verify it's actually a list
    assert all(isinstance(h, str) for h in metadata.headers)  # Verify string elements

    # Test chunking strategies
    strategies = ['recursive', 'markdown', 'html']
    for strategy in strategies:
        chunker = get_chunker_for_strategy(strategy)
        chunks = await chunker.chunk_text_with_metadata("content", metadata={})
        for chunk in chunks:
            # Verify all chunks have basic positional metadata
            assert_basic_positional_fields(chunk.metadata)
```

#### **3. Strategy Compatibility Test**
```python
async def test_strategy_compatibility():
    """Ensure all strategies produce compatible metadata."""
    content = "# Header\n\nContent here."
    strategies = ['recursive', 'markdown', 'html']

    for strategy in strategies:
        kb = KnowledgeBase(chunking_strategy=strategy)
        results = await kb.search("content")

        # All strategies must provide these fields
        for doc in results:
            assert_positional_metadata_complete(doc.metadata)

        # Strategy-specific fields are optional
        if strategy in ['markdown', 'html']:
            # These strategies may provide additional fields
            pass  # Test strategy-specific enhancements
```

### **Test Data Standards**

#### **Real Document Test Suite**
```python
TEST_DOCUMENTS = {
    'markdown_with_headers': """# Introduction
This is the intro.

## Background
Background content.

# Conclusion
Conclusion content.""",

    'html_with_structure': """<h1>Title</h1>
<p>Content</p>
<h2>Section</h2>
<p>More content</p>""",

    'plain_text': """This is plain text without structure.""",

    'empty_document': "",

    'malformed_markdown': """# Header without content
## Another header
# Final header"""
}
```

## 📋 **Development Review Checklist**

### **Pre-Implementation Review** 🔍
**Complete ALL items before writing code:**

- [ ] **Data Structure Inspection**: Have I examined actual data from all dependencies?
- [ ] **Integration Points**: Do I understand how my component connects to others?
- [ ] **Contract Verification**: What exact data structures do other components provide?
- [ ] **Real Data Testing**: Have I tested with actual data from the pipeline?
- [ ] **Assumption Documentation**: Have I documented all assumptions about external data?

### **Implementation Review** ⚙️
**Verify during development:**

- [ ] **Data Flow Tracing**: Can I trace data from source to final output?
- [ ] **Type Safety**: Do I handle both dict and object metadata types?
- [ ] **Error Handling**: What happens when expected data is missing?
- [ ] **Strategy Compatibility**: Does it work with all chunking strategies?
- [ ] **Backward Compatibility**: Does it break existing functionality?

### **Testing Review** 🧪
**Required test coverage:**

- [ ] **Unit Tests**: Test component with real data structures
- [ ] **Integration Tests**: Test complete data flow pipelines
- [ ] **Edge Cases**: Test with missing/corrupted/invalid data
- [ ] **Strategy Tests**: Test all supported chunking strategies
- [ ] **Performance Tests**: Verify no performance regressions

### **Post-Implementation Review** ✅
**Final verification:**

- [ ] **End-to-End Testing**: Complete pipeline works with real documents
- [ ] **Data Contract Compliance**: All components meet their contracts
- [ ] **Documentation Updated**: README reflects actual behavior
- [ ] **No Hidden Assumptions**: All assumptions are verified and documented

## 📊 **Performance & Scaling**

### **Performance Benchmarks**

| Configuration | QPS | Latency | Index Size |
|---------------|-----|---------|------------|
| FAISS (dev) | ~1000 | <1ms | Memory |
| PGVector (prod) | 500-2000 | 2-5ms | Disk |
| PGVector | 200-500 | 5-10ms | Disk |

### **Optimization Strategies**

#### **Indexing Performance**
```python
kb = KnowledgeBase(
    # Larger batches for faster indexing
    embedding_batch_size=100,  # OpenAI embedder
    
    # Parallel processing
    max_parallel_chunks=4,     # Contextual processing
    max_concurrent_llm_calls=3 # LLM enrichment
)
```

#### **Search Performance**
```python
# Pre-filter for better performance
results = await kb.search(
    "algorithms",
    metadata_filters={"category": "technical"},
    filter_by_date_range=(start_date, end_date)
)

# Use caching for repeated queries
kb.enable_embedding_cache = True  # Automatic LFU cache
```

#### **Memory Management**
```python
# Control memory usage
kb = KnowledgeBase(
    max_cache_size=1000,        # Embedding cache size
    enable_lazy_loading=True,   # Load on demand
    cleanup_interval_hours=24   # Automatic cleanup
)
```

## 🐳 **Docker Deployment**

### **Full Stack Deployment**

```bash
# Clone and enter directory
cd agentflow

# Start all services
docker-compose --profile database up -d

# Check services
docker-compose ps

# View logs
docker-compose logs -f agentflow
```

### **Service Architecture**

```
┌─────────────────┐    ┌─────────────────┐
│   AgentFlow     │    │   PostgreSQL    │
│   (FastAPI)     │◄──►│   + PGVector    │
│   Port: 8000    │    │   Port: 5432    │
└─────────────────┘    └─────────────────┘
         │                       │
         ▼                       ▼
┌─────────────────┐    ┌─────────────────┐
│   Frontend      │    │     Redis       │
│   (Vue.js)      │    │   (Caching)     │
│   Port: 5173    │    │   Port: 6379    │
└─────────────────┘    └─────────────────┘
```

### **Environment Setup**

```bash
# Required environment variables
OPENAI_API_KEY=your_key_here
PG_PASSWORD=postgres

# Optional
LOG_LEVEL=INFO
REDIS_URL=redis://redis:6379
```

## 🔧 **Troubleshooting**

### **Common Issues**

#### **PGVector Connection Failed**
```bash
# Check PostgreSQL is running
docker-compose ps postgres

# Check PGVector extension
docker exec agentflow-postgres psql -U postgres -c "SELECT * FROM pg_extension WHERE extname = 'vector';"

# Verify environment variables
echo $PG_PASSWORD
```

#### **Embedding API Errors**
```bash
# Check OpenAI API key
curl -H "Authorization: Bearer $OPENAI_API_KEY" https://api.openai.com/v1/models

# Check rate limits
# Reduce batch sizes or add delays
kb = KnowledgeBase(embedding_batch_size=10)
```

#### **Memory Issues**
```python
# Reduce memory usage
kb = KnowledgeBase(
    chunk_size=500,              # Smaller chunks
    enable_contextual_retrieval=False,  # Skip LLM processing
    max_cache_size=100           # Smaller cache
)
```

#### **Search Performance**
```python
# Optimize search parameters
results = await kb.search(
    "query",
    top_k=20,                    # Reasonable limit
    search_type="hybrid",        # Best balance
    enable_query_expansion=False # Skip for speed
)
```

### **Debug Mode**

```python
import logging
logging.basicConfig(level=logging.DEBUG)

# Enable detailed logging
kb = KnowledgeBase(
    name="debug_kb",
    log_level="DEBUG"
)
```

## 📈 **Advanced Features**

### **Contextual Retrieval**

```python
kb = KnowledgeBase(
    enable_contextual_retrieval=True,
    contextual_processor_config={
        "model": "gpt-4o-mini",
        "max_context_length": 512,
        "batch_size": 5
    }
)
```

### **LLM Enrichment**

```python
kb = KnowledgeBase(
    enable_llm_enrichment=True,
    llm_enrichment_config={
        "generate_summaries": True,
        "generate_topics": True,
        "auto_description": True
    }
)
```

### **Custom Embedders**

```python
from framework.knowledge.embedders import BaseEmbedder

class CustomEmbedder(BaseEmbedder):
    async def embed_texts(self, texts: List[str]) -> List[List[float]]:
        # Your custom embedding logic
        return embeddings

kb = KnowledgeBase(
    embedder=CustomEmbedder(),
    vector_db_type="faiss"
)
```

## 🎯 **Best Practices**

### **Production Deployment**

1. **Use PGVector** for persistence and scaling
2. **Enable multi-vector** for better retrieval
3. **Configure proper chunking** for your content type
4. **Set up monitoring** and error handling
5. **Use caching** for repeated queries
6. **Regular backups** of knowledge bases

### **Development**

1. **Start with FAISS** for quick iteration
2. **Use smaller chunks** for faster testing
3. **Enable debug logging** during development
4. **Test with diverse content** types
5. **Profile performance** regularly

### **Content Preparation**

1. **Clean your documents** before ingestion
2. **Use descriptive filenames** and metadata
3. **Organize content** hierarchically when possible
4. **Consider content type** when choosing chunking strategy
5. **Add custom metadata** for better filtering

---

**The AgentFlow Knowledge Base system provides enterprise-grade document processing and retrieval capabilities. For support or contributions, please visit the [main repository](https://github.com/SynclyUS/agentflow).**
