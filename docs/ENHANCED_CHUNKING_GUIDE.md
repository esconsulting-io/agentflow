# Enhanced Chunking System Guide

## Overview

Our enhanced chunking system provides sophisticated document processing capabilities with multiple strategies, token awareness, quality validation, and document-type-specific optimizations. This system is designed to improve the quality of chunks for better retrieval and LLM performance.

## Key Features

### 🔧 Multiple Chunking Strategies
- **Recursive**: Hierarchical splitting preserving semantic structure
- **Semantic**: Content-aware chunking using embeddings
- **Token-Aware**: Optimized for LLM token limits
- **Document-Specific**: Specialized handling for different file types

### 📊 Quality Metrics & Validation
- Automatic quality scoring and validation
- Token counting and optimization
- Size distribution analysis
- Content coherence measurement

### 🎯 Document Type Optimization
- PDF: Enhanced table and structure preservation
- DOCX: Header and formatting awareness
- Markdown: Structure-preserving chunking
- Code: Function and class boundary respect
- HTML: Semantic tag-aware processing

### 🔄 Backward Compatibility
- Seamless integration with existing configurations
- Legacy parameter support
- Gradual migration path

## Quick Start

### Basic Usage

```python
from framework.knowledge.chunking import ChunkingConfig, ChunkingStrategy, DocumentSplitter

# Create a basic configuration
config = ChunkingConfig(
    strategy=ChunkingStrategy.RECURSIVE,
    chunk_size=1000,
    overlap_percentage=0.15,
    length_function=LengthFunction.TOKEN
)

# Create and use chunker
chunker = DocumentSplitter.create_chunker(config)
enhanced_docs = chunker.chunk_text(content, metadata)
```

### With Knowledge Base

```python
from framework.knowledge.chunking import ChunkingConfig, ChunkingStrategy
from framework.models.agent_models import KnowledgeConfig

# Create enhanced chunking configuration
chunking_config = ChunkingConfig(
    strategy=ChunkingStrategy.SEMANTIC,
    chunk_size=800,
    semantic_similarity_threshold=0.8,
    min_tokens_per_chunk=50,
    max_tokens_per_chunk=1200
)

# Use in knowledge configuration
knowledge_config = KnowledgeConfig(
    name="my_knowledge_base",
    source_type="pdf",
    source_paths=["path/to/document.pdf"],
    chunking_config=chunking_config
)
```

## Configuration Options

### ChunkingConfig Parameters

#### Strategy Selection
```python
class ChunkingStrategy(str, Enum):
    RECURSIVE = "recursive"      # Hierarchical splitting (recommended)
    SEMANTIC = "semantic"        # Content-aware splitting
    TOKEN = "token"             # Token-optimized splitting
    MARKDOWN = "markdown"       # Markdown-aware splitting
    HTML = "html"              # HTML structure-aware
    CODE = "code"              # Code structure-aware
    CHARACTER = "character"     # Simple character-based
```

#### Length Functions
```python
class LengthFunction(str, Enum):
    TOKEN = "token"          # Count tokens (recommended for LLMs)
    CHARACTER = "character"  # Count characters
    WORD = "word"           # Count words
```

#### Overlap Strategies
```python
class OverlapStrategy(str, Enum):
    PERCENTAGE = "percentage"  # Percentage of chunk size
    FIXED = "fixed"           # Fixed number of units
    SENTENCE = "sentence"     # Complete sentences only
```

### Key Configuration Options

```python
ChunkingConfig(
    # Core settings
    strategy=ChunkingStrategy.RECURSIVE,
    length_function=LengthFunction.TOKEN,
    chunk_size=1000,                      # Target chunk size
    
    # Size constraints
    min_chunk_size=100,                   # Minimum acceptable size
    max_chunk_size=2000,                  # Maximum allowed size
    min_tokens_per_chunk=50,              # Minimum tokens (if using token counting)
    max_tokens_per_chunk=1500,            # Maximum tokens
    
    # Overlap configuration
    overlap_strategy=OverlapStrategy.PERCENTAGE,
    overlap_percentage=0.15,              # 15% overlap
    chunk_overlap=200,                    # Fixed overlap (if using FIXED strategy)
    
    # Quality controls
    discard_short_chunks=True,            # Remove chunks below minimum
    merge_small_chunks=True,              # Combine small adjacent chunks
    preserve_sentence_boundaries=True,     # Don't break sentences
    preserve_paragraph_boundaries=True,    # Respect paragraph structure
    
    # Semantic chunking (when strategy=SEMANTIC)
    semantic_similarity_threshold=0.76,    # Similarity threshold for breaks
    semantic_buffer_size=1,               # Sentences in sliding window
    
    # Document processing
    preserve_headers=True,                # Keep header information
    preserve_code_blocks=True,            # Preserve code structure
    add_document_context=True,            # Add document metadata to chunks
    
    # Token configuration
    encoding_name="cl100k_base",          # Tokenizer to use (GPT-3.5/4)
)
```

## Document Type Configurations

### Predefined Configurations

The system includes optimized configurations for different document types:

```python
from framework.knowledge.chunking import get_document_type_config

# Get predefined config for document type
pdf_config = get_document_type_config('pdf')
markdown_config = get_document_type_config('markdown')
code_config = get_document_type_config('code')
```

#### PDF Documents
```python
pdf_config = ChunkingConfig(
    strategy=ChunkingStrategy.RECURSIVE,
    chunk_size=800,
    overlap_percentage=0.2,
    preserve_paragraph_boundaries=True,
    min_tokens_per_chunk=75
)
```

#### Markdown Documents
```python
markdown_config = ChunkingConfig(
    strategy=ChunkingStrategy.MARKDOWN,
    chunk_size=1200,
    overlap_percentage=0.1,
    preserve_headers=True,
    preserve_code_blocks=True
)
```

#### Code Files
```python
code_config = ChunkingConfig(
    strategy=ChunkingStrategy.CODE,
    chunk_size=1500,
    overlap_percentage=0.05,
    preserve_code_blocks=True,
    min_tokens_per_chunk=25
)
```

## Advanced Features

### Semantic Chunking

Semantic chunking uses embeddings to identify natural break points:

```python
semantic_config = ChunkingConfig(
    strategy=ChunkingStrategy.SEMANTIC,
    chunk_size=1000,
    semantic_similarity_threshold=0.8,    # Higher = more granular
    semantic_buffer_size=2                # Larger window = more context
)
```

**How it works:**
1. Split text into sentences
2. Generate embeddings for sentence groups
3. Find break points where similarity drops
4. Create chunks at natural topic boundaries

**Requirements:**
- OpenAI API key (for embeddings)
- Internet connection
- Higher processing time

### Token-Aware Chunking

Optimized for LLM token limits:

```python
token_config = ChunkingConfig(
    strategy=ChunkingStrategy.TOKEN,
    length_function=LengthFunction.TOKEN,
    chunk_size=1000,                    # Token count, not characters
    min_tokens_per_chunk=50,
    max_tokens_per_chunk=1500,
    encoding_name="cl100k_base"         # GPT-3.5/4 tokenizer
)
```

**Benefits:**
- Precise token counting
- Prevents LLM context overflow
- Better budget control
- Optimal chunk sizes for specific models

### Quality Metrics

Each chunk includes comprehensive quality metrics:

```python
class ChunkQualityMetrics:
    token_count: int                    # Exact token count
    character_count: int                # Character count
    word_count: int                     # Word count
    sentence_count: int                 # Number of sentences
    paragraph_count: int                # Number of paragraphs
    semantic_coherence_score: float     # Semantic coherence (if available)
```

### Enhanced Metadata

Chunks include rich metadata for better retrieval:

```python
{
    "source_file": "document.pdf",
    "source_type": "pdf",
    "chunk_strategy": "recursive",
    "chunk_index": 5,
    "total_chunks": 25,
    "token_count": 892,
    "character_count": 3456,
    "chunk_quality": {
        "token_count": 892,
        "quality_score": 85.3
    },
    "last_modified": 1703123456,
    "file_size": 1048576,
    "page_count": 15              # PDF specific
}
```

## Optimization Tools

### Chunking Optimizer Script

Use the built-in optimizer to find the best configuration:

```bash
# Basic analysis
python scripts/chunking_optimizer.py document.pdf

# Quick analysis with fewer configurations
python scripts/chunking_optimizer.py --quick document.pdf

# Custom configuration testing
python scripts/chunking_optimizer.py \
    --custom-config \
    --strategy semantic \
    --chunk-size 800 \
    --overlap-percentage 0.2 \
    document.pdf

# Analyze multiple files
python scripts/chunking_optimizer.py \
    --output results.json \
    document1.pdf document2.md document3.txt
```

### Output Analysis

The optimizer provides:
- **Quality scores** for each strategy
- **Processing time** comparisons
- **Size distribution** analysis
- **Recommendations** by file type
- **Best practices** suggestions

Example output:
```
Analysis for: technical_manual.pdf
================================================
File size: 2,456,789 bytes
File type: pdf
Strategies tested: 8

Best overall strategy: recursive_token_1000
Quality score: 87.3/100
Reason: Highest overall quality score considering chunk consistency

Fastest strategy: recursive_character_1000
Processing time: 0.234s

Recommended for pdf files: recursive_token_800
Reason: Recursive chunking with larger chunks works well for PDF content
```

## Migration Guide

### From Legacy System

The new system is backward compatible. Existing configurations work unchanged:

```python
# Legacy (still works)
source = FileKnowledgeSource(
    paths=["document.txt"],
    chunk_size=1000,
    chunk_overlap=200
)

# Enhanced (recommended)
config = ChunkingConfig(
    strategy=ChunkingStrategy.RECURSIVE,
    chunk_size=1000,
    overlap_percentage=0.2,
    length_function=LengthFunction.TOKEN
)
source = FileKnowledgeSource(
    paths=["document.txt"],
    chunking_config=config
)
```

### Gradual Migration

1. **Start with defaults**: Use document type configs
2. **Test with optimizer**: Find optimal settings
3. **Implement gradually**: Replace configurations one at a time
4. **Monitor quality**: Use quality metrics to validate improvements

## Best Practices

### Strategy Selection

| Document Type | Recommended Strategy | Reason |
|---------------|---------------------|---------|
| Technical docs | `RECURSIVE` + `TOKEN` | Good structure preservation, token awareness |
| Research papers | `SEMANTIC` | Maintains topical coherence |
| Code repositories | `CODE` | Respects function/class boundaries |
| Web content | `HTML` | Preserves semantic structure |
| General text | `RECURSIVE` | Best all-around performance |

### Size Optimization

```python
# For embedding models (typical: 512 tokens)
ChunkingConfig(chunk_size=400, max_tokens_per_chunk=500)

# For LLM context (GPT-3.5: 4k, GPT-4: 8k)
ChunkingConfig(chunk_size=1000, max_tokens_per_chunk=1500)

# For retrieval optimization
ChunkingConfig(chunk_size=800, overlap_percentage=0.15)
```

### Quality Optimization

1. **Use token-aware chunking** for LLM applications
2. **Enable semantic chunking** for long documents
3. **Preserve boundaries** (sentences, paragraphs)
4. **Monitor quality metrics** and adjust thresholds
5. **Test with your specific content** using the optimizer

### Performance Considerations

- **Semantic chunking**: Slower but higher quality
- **Token counting**: Slight overhead but better precision
- **Large overlaps**: More storage but better context
- **Small chunks**: Better precision but more processing

## Troubleshooting

### Common Issues

#### No chunks produced
```python
# Check minimum size requirements
config.min_chunk_size = 50  # Lower threshold
config.discard_short_chunks = False  # Keep short chunks
```

#### Chunks too large/small
```python
# Adjust size constraints
config.chunk_size = 800           # Target size
config.max_chunk_size = 1200      # Hard limit
config.min_chunk_size = 100       # Minimum size
```

#### Semantic chunking fails
```python
# Check OpenAI API key
export OPENAI_API_KEY="your-key-here"

# Fallback to recursive
config.strategy = ChunkingStrategy.RECURSIVE
```

#### Poor quality scores
```python
# Increase overlap for better context
config.overlap_percentage = 0.2

# Enable boundary preservation
config.preserve_sentence_boundaries = True
config.preserve_paragraph_boundaries = True

# Use token-aware sizing
config.length_function = LengthFunction.TOKEN
```

### Debugging

Enable detailed logging:
```python
import logging
logging.getLogger('framework.knowledge.chunking').setLevel(logging.DEBUG)
```

Use the test suite:
```bash
python -m pytest tests/core/test_enhanced_chunking.py -v
```

## API Reference

### Core Classes

- `ChunkingConfig`: Configuration for chunking strategies
- `DocumentSplitter`: Factory for creating chunkers
- `EnhancedDocument`: Document with quality metrics
- `ChunkQualityMetrics`: Quality measurement data

### Factory Methods

- `DocumentSplitter.create_chunker(config)`: Create chunker from config
- `get_document_type_config(doc_type)`: Get predefined config

### Knowledge Source Integration

All knowledge sources support the enhanced chunking:
- `FileKnowledgeSource(paths, chunking_config=config)`
- `PdfKnowledgeSource(paths, chunking_config=config)`
- `DocxKnowledgeSource(paths, chunking_config=config)`
- `UrlKnowledgeSource(urls, chunking_config=config)`

## Examples

### Example 1: Basic Setup

```python
from framework.knowledge.chunking import ChunkingConfig, ChunkingStrategy
from framework.knowledge.sources.file import FileKnowledgeSource

# Create configuration
config = ChunkingConfig(
    strategy=ChunkingStrategy.RECURSIVE,
    chunk_size=1000,
    overlap_percentage=0.15,
    min_tokens_per_chunk=50
)

# Create source with enhanced chunking
source = FileKnowledgeSource(
    paths=["documents/manual.txt"],
    chunking_config=config
)

# Process documents
async for document in source.load():
    print(f"Chunk {document.metadata['chunk_index']}: {len(document.content)} chars")
    print(f"Tokens: {document.metadata.get('token_count', 'N/A')}")
    print(f"Quality: {document.metadata.get('chunk_quality', {}).get('quality_score', 'N/A')}")
```

### Example 2: Semantic Chunking for Research

```python
# Configuration for research papers
research_config = ChunkingConfig(
    strategy=ChunkingStrategy.SEMANTIC,
    chunk_size=1200,
    semantic_similarity_threshold=0.8,
    preserve_headers=True,
    add_document_context=True
)

source = PdfKnowledgeSource(
    paths=["research/paper.pdf"],
    chunking_config=research_config
)
```

### Example 3: Code Repository Processing

```python
# Configuration for code files
code_config = ChunkingConfig(
    strategy=ChunkingStrategy.CODE,
    chunk_size=1500,
    overlap_percentage=0.05,
    preserve_code_blocks=True,
    min_tokens_per_chunk=25
)

source = FileKnowledgeSource(
    paths=["src/*.py"],
    chunking_config=code_config
)
```

### Example 4: Optimization Workflow

```python
from framework.knowledge.chunking import DocumentSplitter, get_document_type_config

# Start with document type default
config = get_document_type_config('pdf')

# Customize based on requirements
config.chunk_size = 800
config.semantic_similarity_threshold = 0.85

# Test and validate
chunker = DocumentSplitter.create_chunker(config)
chunks = chunker.chunk_text(content, metadata)

# Analyze quality
for chunk in chunks:
    quality = chunk.quality_metrics
    print(f"Quality score: {quality.semantic_coherence_score}")
    print(f"Token efficiency: {quality.token_count / config.chunk_size}")
```

---

## Support and Contributing

For issues or improvements to the chunking system:
1. Check the troubleshooting section
2. Run the test suite to verify functionality
3. Use the optimizer tool to find optimal settings
4. Consult the API reference for detailed parameters

The enhanced chunking system is designed to be flexible and extensible. Custom chunking strategies can be implemented by extending the `BaseChunker` class. 