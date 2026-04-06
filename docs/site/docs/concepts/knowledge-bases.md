# Knowledge Bases

Knowledge bases give agents access to your organization's documents and data. AgentFlow provides a full document pipeline — ingestion, chunking, embedding, and hybrid retrieval — backed by PGVector with tenant isolation.

## Creating a knowledge base

### From a URL

```python
kb = await af.KnowledgeBase.create(
    name="Product Documentation",
    description="Public product docs and API reference",
    url="https://docs.example.com",
    chunk_size=1500,
    overlap_percentage=0.15,
)
```

### Via REST API

```bash
POST /api/knowledge-bases/create-from-url
{
  "name": "Product Documentation",
  "description": "Public product docs and API reference",
  "url": "https://docs.example.com",
  "chunk_size": 1500,
  "overlap_percentage": 0.15,
  "vector_db_type": "pgvector"
}
```

File uploads are supported via multipart form data on the REST API.

## Search

Knowledge base search supports multiple retrieval strategies:

```python
results = await kb.search(
    query="How do I configure SSO?",
    limit=10,
    search_type="hybrid",           # "semantic", "keyword", or "hybrid"
    similarity_threshold=0.1,
    enable_mmr=True,                # Maximal Marginal Relevance for diversity
    mmr_lambda=0.5,                 # Balance: 1.0 = relevance, 0.0 = diversity
    enable_query_rewrite=True,      # LLM-powered query rewriting
    enable_hyde=True,               # Hypothetical Document Embeddings
)

for result in results:
    print(f"Score: {result.score:.2f} | Source: {result.source_file}")
    print(f"  {result.content[:200]}...")
```

### Search strategies

| Strategy | What it does |
|---|---|
| **Semantic** | Embedding-based similarity search using PGVector |
| **Keyword** | BM25-style keyword matching |
| **Hybrid** | Combines semantic and keyword with configurable `alpha` weighting |
| **HyDE** | Generates a hypothetical answer, then searches for documents similar to it |
| **MMR** | Maximal Marginal Relevance — balances relevance with result diversity |
| **Query rewrite** | LLM rewrites the user query for better retrieval before searching |
| **Query expansion** | Expands the query with related terms for broader recall |
| **Reranking** | Post-retrieval reranking for improved precision |

## Binding knowledge bases to agents

Knowledge bases become part of an agent's context when bound:

```python
agent = await af.Agent.get("SupportAgent")

# Bind a KB
await agent.register_knowledge_base("Product Documentation")

# Agent now automatically searches this KB during conversations
response = await agent.run("How do I configure SSO?")

# Search a specific KB through the agent
results = await agent.search_knowledge_base(
    "Product Documentation",
    query="SSO configuration",
    limit=5,
)
```

You can also pass knowledge base IDs per-request for ad-hoc retrieval:

```bash
POST /agent/{agent_id}/chat
{
  "message": "How do I configure SSO?",
  "knowledge_base_ids": ["kb_abc123"],
  "stream": true
}
```

## Configuration

### Chunking

| Parameter | Default | Description |
|---|---|---|
| `chunk_size` | 1500 | Maximum tokens per chunk |
| `overlap_percentage` | 0.15 | Overlap between consecutive chunks (0.0–1.0) |
| `chunking_strategy` | auto | Strategy for splitting documents |

### Vector storage

AgentFlow uses **PGVector** for vector storage with:

- Tenant-scoped collections for data isolation
- HNSW indexing for fast approximate nearest neighbor search
- Configurable embedding models

## Knowledge base lifecycle

```bash
# List all knowledge bases
GET /api/knowledge-bases

# Get KB details
GET /api/knowledge-bases/{kb_id}

# Search
POST /api/knowledge-bases/{kb_id}/search

# Get files in a KB
GET /api/knowledge-bases/{kb_id}/files

# Get documents (chunks)
GET /api/knowledge-bases/{kb_id}/documents

# Get summary / stats
GET /api/knowledge-bases/{kb_id}/summary

# Update KB metadata
PUT /api/knowledge-bases/{kb_id}

# Refresh / re-index
POST /api/knowledge-bases/{kb_id}/refresh

# Delete a document
DELETE /api/knowledge-bases/{kb_id}/documents/{doc_id}

# Delete the KB
DELETE /api/knowledge-bases/{kb_id}
```

## Agent-scoped KB endpoints

```bash
# List KBs bound to an agent
GET /agent/{agent_id}/kb

# Search a specific KB through an agent
POST /agent/{agent_id}/kb/{kb_name}/search
```